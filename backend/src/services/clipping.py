"""Transactional clipping-report / recompute / outbound / re-record workflow.

所有写动作都在每个 run 的事务咨询锁内分配共享单调序号并完成判定，
因此补报与出库确认并发时，序号与可见状态严格按事务办成（提交）先后线性化。
"""
import hashlib
import json
from collections import defaultdict
from uuid import uuid4

from src.database import pool
from src.domain import clipping
from src.domain.contract import Parameters
from src.errors import Problem
from src.models import audit, clipping as store, datasets, runs
from src.services.publication import publication


def _approved_release(run_id):
    # 削顶流程发生在批次放行（review approve + release）之后。
    return publication(run_id)


def _lock(conn, run_id):
    # 64 位稳定哈希作为每个 run 的事务咨询锁键，串行化同一批次的全部写动作。
    digest = hashlib.sha256(f"clipping-workflow:{run_id}".encode()).digest()
    key = int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (key,))


def _load_batch(conn, run_id):
    run = runs.require_run(conn, run_id)
    dataset = datasets.retrieve(conn, run["dataset_id"])
    if dataset is None:
        raise Problem(404, "dataset_missing", "Observation batch was not found.")
    params = Parameters.model_validate(run["parameters"])
    return run, dataset, params


def _all_report_excluded(reports):
    excluded = []
    seen = set()
    for report in reports:
        for window_id in report["window_ids"]:
            if window_id not in seen:
                seen.add(window_id)
                excluded.append(window_id)
    return excluded


# ---------------------------------------------------------------------------
# 削顶补报
# ---------------------------------------------------------------------------

def file_report(run_id, data, actor_id):
    _approved_release(run_id)
    with pool.connection() as conn:
        _lock(conn, run_id)
        _run, dataset, params = _load_batch(conn, run_id)
        rows = dataset["rows"]
        try:
            window_ids = clipping.validate_window_ids(rows, data.window_ids)
        except ValueError as error:
            raise Problem(422, "unknown_window", str(error)) from None
        window_set = set(window_ids)
        clipped_bells = sorted({row["bell"] for row in rows if row["id"] in window_set})
        tainted = clipping.tainted_profiles(rows, params.cepstral_terms, window_set)
        sequence = store.next_sequence(conn, run_id)
        report = store.insert_report(
            conn, run_id, dataset["id"], sequence, window_ids, clipped_bells,
            tainted, data.note, actor_id,
        )
        audit.record(conn, actor_id, "clipping.reported", run_id,
                     {"sequence": sequence, "window_count": len(window_ids),
                      "clipped_bells": clipped_bells, "tainted_profiles": tainted})
        return report


def list_reports(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        return store.list_reports(conn, run_id)


# ---------------------------------------------------------------------------
# 重算放行（按已生效的全部补报）
# ---------------------------------------------------------------------------

def recompute_release(run_id, actor_id):
    _approved_release(run_id)
    with pool.connection() as conn:
        _lock(conn, run_id)
        _run, dataset, params = _load_batch(conn, run_id)
        reports = store.list_reports(conn, run_id)
        excluded = _all_report_excluded(reports)
        try:
            snapshot = clipping.recompute(dataset["rows"], params.cepstral_terms, excluded)
            json.dumps(snapshot, allow_nan=False)
        except ValueError as error:
            raise Problem(422, "recompute_unavailable", str(error)) from None
        row = store.insert_recomputation(
            conn, run_id, actor_id,
            [report["id"] for report in reports],
            [report["sequence"] for report in reports],
            excluded, snapshot,
        )
        audit.record(conn, actor_id, "clipping.recomputed", run_id,
                     {"report_count": len(reports), "excluded_count": len(excluded),
                      "gate_passed": snapshot["gate"]["passed"],
                      "eligible_bells": snapshot["eligible_bell_ids"]})
        return row


def latest_recompute(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        row = store.latest_recomputation(conn, run_id)
    if row is None:
        raise Problem(404, "recompute_missing", "No clipping recomputation has been run for this release.")
    return row


def list_recomputations(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        return store.list_recomputations(conn, run_id)


# ---------------------------------------------------------------------------
# 出库确认（与补报并发，按办成先后认定依据）
# ---------------------------------------------------------------------------

def confirm_outbound(run_id, data, actor_id):
    released = _approved_release(run_id)
    with pool.connection() as conn:
        _lock(conn, run_id)
        _run, dataset, params = _load_batch(conn, run_id)
        rows = dataset["rows"]
        reports = store.list_reports(conn, run_id)
        watermark = max((report["sequence"] for report in reports), default=0)
        sequence = store.next_sequence(conn, run_id)
        confirmation_id = uuid4()
        store.insert_confirmation(conn, confirmation_id, run_id, sequence,
                                   data.bell_ids, data.note, actor_id)

        # 本确认之前已有任何生效补报 -> 按全部补报重算口径逐件认定；
        # 否则本次确认先于补报办成，全部保留原判音依据。
        if reports:
            excluded = _all_report_excluded(reports)
            try:
                snapshot = clipping.recompute(rows, params.cepstral_terms, excluded)
            except ValueError as error:
                raise Problem(422, "recompute_unavailable", str(error)) from None
            classification = {bell["bell"]: bell for bell in snapshot["bells"]}
            basis = clipping.BASIS_RECOMPUTED
        else:
            original = clipping.original_bell_classification(
                rows, released["artifact"]["records"],
                gate_passed=bool(released["handoff"]["eligible"]),
            )
            classification = original
            snapshot = None
            basis = clipping.BASIS_ORIGINAL

        confirmed, waiting = [], []
        for bell_id in data.bell_ids:
            bell = classification.get(bell_id)
            if bell is None or bell.get("kind") != "replica":
                raise Problem(422, "unknown_bell",
                               f"Bell {bell_id} is not a replica bell in this batch.")
            if not bell["outbound_eligible"]:
                waiting.append({"bell": bell_id, "profile": bell["profile"],
                                "reasons": bell["waiting_reasons"]})
                continue
            detail = {
                "basis_rule": "all_effective_reports" if basis == clipping.BASIS_RECOMPUTED
                              else "original_release_voucher",
                "report_watermark": watermark,
                "gate": (snapshot["gate"] if snapshot is not None
                         else {"metric": "reference_holdout_accuracy",
                               "value": released["handoff"].get("observed"),
                               "threshold": 0.85, "passed": bool(released["handoff"]["eligible"])}),
                "judgment": bell["judgment"],
                "window_judgments": bell["window_judgments"],
                "invalid_window_ids": bell["invalid_window_ids"],
                "tainted_profiles": (snapshot["tainted_profiles"] if snapshot is not None else []),
            }
            event = store.insert_outbound_event(
                conn,
                confirmation_id=confirmation_id, run_id=run_id, dataset_id=dataset["id"],
                sequence=sequence, bell=bell_id, profile=bell["profile"], basis=basis,
                judgment=bell["judgment"], report_watermark=watermark,
                used_window_ids=bell["used_window_ids"], detail=detail, actor_id=actor_id,
            )
            confirmed.append(event)

        audit.record(conn, actor_id, "outbound.confirmed", run_id,
                     {"sequence": sequence, "basis": basis, "report_watermark": watermark,
                      "confirmed_bells": [event["bell"] for event in confirmed],
                      "waiting": waiting})
        return {
            "confirmation_id": confirmation_id,
            "sequence": sequence,
            "basis": basis,
            "report_watermark": watermark,
            "confirmed": confirmed,
            "waiting": waiting,
        }


def list_confirmations(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        return {
            "confirmations": store.list_confirmations(conn, run_id),
            "events": store.list_outbound_events(conn, run_id),
        }


# ---------------------------------------------------------------------------
# 补录复判与召回
# ---------------------------------------------------------------------------

def submit_supplementary(run_id, data, actor_id):
    _approved_release(run_id)
    row_dicts = [row.model_dump() for row in data.rows]
    bell = data.bell
    with pool.connection() as conn:
        _lock(conn, run_id)
        _run, dataset, params = _load_batch(conn, run_id)
        rows = dataset["rows"]
        original_bells = [row for row in rows if row["bell"] == bell and row["reading_kind"] == "replica"]
        if not original_bells:
            raise Problem(422, "unknown_bell", f"Bell {bell} is not a replica bell in this batch.")
        profile = data.profile or original_bells[0]["profile"]
        if any(row["profile"] != profile for row in row_dicts):
            raise Problem(422, "profile_mismatch", "All supplementary windows must share the bell profile.")
        window_ids = [row["id"] for row in row_dicts]
        if len(set(window_ids)) != len(window_ids):
            raise Problem(422, "duplicate_window", "Supplementary window ids must be unique within the submission.")
        existing_ids = {row["id"] for row in rows}
        prior = store.list_supplementary(conn, run_id)
        for supplement in prior:
            existing_ids.update(supplement["window_ids"])
        collision = [window_id for window_id in window_ids if window_id in existing_ids]
        if collision:
            raise Problem(409, "supplementary_window_exists",
                          f"Window ids already used by this workflow: {collision[:5]}")

        reports = store.list_reports(conn, run_id)
        excluded = _all_report_excluded(reports)
        snapshot = clipping.recompute(rows, params.cepstral_terms, excluded)
        active_rows = [row for row in rows if row["id"] not in set(excluded)]
        center_layout_map, _ = clipping.center_layout(active_rows, params.cepstral_terms)
        judged = clipping.judge_frames(row_dicts, params.cepstral_terms, center_layout_map, profile)

        supplement = store.insert_supplementary(
            conn, run_id, dataset["id"], bell, profile, row_dicts, window_ids,
            data.note, actor_id,
        )

        active_event = store.active_outbound_event(conn, run_id, bell)
        if active_event is not None:
            previous_judgment = active_event["judgment"]
        else:
            current_bell = next((item for item in snapshot["bells"] if item["bell"] == bell), None)
            previous_judgment = current_bell["judgment"] if current_bell else clipping.JUDGMENT_PENDING

        rejudgment = store.insert_rejudgment(
            conn, run_id, supplement["id"], bell, previous_judgment,
            judged["judgment"], bool(snapshot["gate"]["passed"]), window_ids,
            {"records": judged["records"], "gate": snapshot["gate"],
             "centers": {name: {"window_ids": layout["center_window_ids"]}
                         for name, layout in center_layout_map.items()}},
        )

        recall = None
        if active_event is not None and clipping.recall_transition(
            previous_judgment=previous_judgment, current_judgment=judged["judgment"],
        ):
            recall = store.insert_recall(
                conn, run_id, active_event["id"], rejudgment["id"], bell, window_ids, actor_id,
            )
            store.mark_event_recalled(conn, active_event["id"])
            audit.record(conn, actor_id, "recall.created", run_id,
                         {"bell": bell, "outbound_event_id": str(active_event["id"]),
                          "rejudgment_id": str(rejudgment["id"]),
                          "used_window_ids": window_ids})
        audit.record(conn, actor_id, "supplementary.recorded", run_id,
                     {"bell": bell, "window_count": len(window_ids),
                      "current_judgment": judged["judgment"], "recalled": recall is not None})
        return {"supplementary": supplement, "rejudgment": rejudgment, "recall": recall}


def list_supplementary(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        return {
            "supplementary_recordings": store.list_supplementary(conn, run_id),
            "rejudgments": store.list_rejudgments(conn, run_id),
        }


def list_recalls(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        return store.list_recalls(conn, run_id)


# ---------------------------------------------------------------------------
# 回读
# ---------------------------------------------------------------------------

def overview(run_id):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        reports = store.list_reports(conn, run_id)
        recomputations = store.list_recomputations(conn, run_id)
        confirmations = store.list_confirmations(conn, run_id)
        events = store.list_outbound_events(conn, run_id)
        supplementary = store.list_supplementary(conn, run_id)
        rejudgments = store.list_rejudgments(conn, run_id)
        recalls = store.list_recalls(conn, run_id)
    timeline = clipping.build_timeline(reports, confirmations)
    return {
        "run_id": run_id,
        "ordering": timeline,
        "reports": reports,
        "recomputations": recomputations,
        "confirmations": confirmations,
        "outbound_events": events,
        "outbound_bells": [
            {
                "bell": event["bell"],
                "profile": event["profile"],
                "event_id": event["id"],
                "confirmation_id": event["confirmation_id"],
                "sequence": event["sequence"],
                "basis": event["basis"],
                "judgment": event["judgment"],
                "status": event["status"],
                "report_watermark": event["report_watermark"],
                "used_window_ids": event["used_window_ids"],
                "created_at": event["created_at"],
            } for event in events
        ],
        "supplementary_recordings": supplementary,
        "rejudgments": rejudgments,
        "recalls": recalls,
    }


def bell_readback(run_id, bell):
    with pool.connection() as conn:
        store.require_run(conn, run_id)
        run = runs.require_run(conn, run_id)
        dataset = datasets.retrieve(conn, run["dataset_id"])
        rows = dataset["rows"]
        reports = store.list_reports(conn, run_id)
        events = store.list_outbound_events(conn, run_id)
        supplementary = store.list_supplementary(conn, run_id)
        rejudgments = store.list_rejudgments(conn, run_id)
        recalls = store.list_recalls(conn, run_id)

    bell_rows = [row for row in rows if row["bell"] == bell]
    if not bell_rows:
        raise Problem(404, "bell_missing", f"Bell {bell} is not part of this batch.")

    invalidated_by = defaultdict(list)
    for report in reports:
        for window_id in report["window_ids"]:
            invalidated_by[window_id].append(report["sequence"])

    recordings = [{
        "id": row["id"],
        "profile": row["profile"],
        "striker": row.get("striker"),
        "reading_kind": row["reading_kind"],
        "clipped_feature": clipping.is_clipped_frame(row),
        "invalidated": row["id"] in invalidated_by,
        "invalidated_by_sequences": sorted(invalidated_by.get(row["id"], [])),
    } for row in bell_rows]

    bell_events = [event for event in events if event["bell"] == bell]
    bell_supplementary = [item for item in supplementary if item["bell"] == bell]
    bell_rejudgments = [item for item in rejudgments if item["bell"] == bell]
    bell_recalls = [item for item in recalls if item["bell"] == bell]
    active = [event for event in bell_events if event["status"] == "outbound"]
    if active:
        current_state = "outbound"
    elif bell_events:
        current_state = "recalled"
    else:
        current_state = "waiting"

    return {
        "run_id": run_id,
        "bell": bell,
        "profile": bell_rows[0]["profile"],
        "current_state": current_state,
        "recordings": recordings,
        "outbound": bell_events,
        "supplementary_recordings": bell_supplementary,
        "rejudgments": bell_rejudgments,
        "recalls": bell_recalls,
        # 直接回答“每件放行或召回用了哪些录音”：
        "release_evidence": [
            {"kind": "outbound", "event_id": str(event["id"]), "sequence": event["sequence"],
             "basis": event["basis"], "judgment": event["judgment"], "status": event["status"],
             "used_window_ids": event["used_window_ids"]}
            for event in bell_events
        ],
        "recall_evidence": [
            {"kind": "recall", "recall_id": str(recall["id"]), "reason": recall["reason"],
             "used_window_ids": recall["used_window_ids"], "created_at": recall["created_at"]}
            for recall in bell_recalls
        ],
    }
