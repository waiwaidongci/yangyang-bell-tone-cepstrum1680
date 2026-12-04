"""削顶补报后的短窗失效、倒谱重算与整件出库/召回判定。

口径与任务说明逐条对应：

* 补报列出的涉事短窗一律失效；用这些短窗拟合过的参考中心标记为“被污染”，
  其余录音重新拟合中心并重算实倒谱（数值口径与 ``algorithm.evaluate`` 完全一致）。
* 批次重算仍过原门槛 ``reference_holdout_accuracy >= 0.85``（``contract.RULE``）。
* 每件复制铃出库须同时满足：批次过原门槛、仍有干净短窗、判音仍为正常。
  不满足的铃给出等待原因，留给补录。
* 先于补报“办成”的出库凭证保留原判音依据（``basis='original'``），不被重算改写；
  补录复判只在整件判音 ``normal -> pending_relisten`` 时触发召回。
* 补报与出库确认的先后由 service 层在事务咨询锁内分配的共享单调序号表达，
  本模块只提供与存储无关的判定与时间线拼装，便于脱离数据库单测。
"""
from collections import defaultdict
from types import SimpleNamespace

import numpy as np

from src.domain.algorithm import evaluate as evaluate_cepstrum
from src.domain.contract import RULE
from src.domain.signal_frame import FIELDS, transform

GATE_METRIC = RULE["metric"]            # reference_holdout_accuracy
GATE_THRESHOLD = float(RULE["threshold"])  # 0.85，原验收门槛
DISTANCE_GATE = 0.34                    # 与 algorithm.evaluate 的逐窗音色门槛同口径
CLIP_RAIL = 2.999                       # 输入幅值域为 [-3, 3]，贴轨即削顶嫌疑
CLIP_MIN_RAIL_SAMPLES = 2              # 至少两个样本顶在幅值轨（平顶特征）

JUDGMENT_NORMAL = "normal"
JUDGMENT_PENDING = "pending_relisten"

BASIS_ORIGINAL = "original"
BASIS_RECOMPUTED = "recomputed"

# 整件等待补录的原因码。
WAIT_GATE_FAILED = "batch_gate_not_met"
WAIT_NO_CLEAN_WINDOW = "no_clean_window"
WAIT_NO_USABLE_FEATURE = "no_usable_cepstrum"
WAIT_JUDGMENT_PENDING = "judgment_pending_relisten"

RECALL_REASON_NORMAL_TO_PENDING = "normal_to_pending_relisten"


# ---------------------------------------------------------------------------
# 削顶识别与补报校验
# ---------------------------------------------------------------------------

def is_clipped_frame(row, *, rail=CLIP_RAIL, min_rail_samples=CLIP_MIN_RAIL_SAMPLES):
    """一帧 32 点短窗是否呈削顶特征：多个采样点顶在 ±3 幅值轨。

    补报以人工/技师核定的 window_ids 为准；本函数用于扫描与核对，不替代补报。
    """
    rail_hits = sum(1 for key in FIELDS if abs(float(row[key])) >= rail)
    return rail_hits >= min_rail_samples


def detect_clipped_window_ids(rows, *, rail=CLIP_RAIL, min_rail_samples=CLIP_MIN_RAIL_SAMPLES):
    """返回批次内呈削顶特征的全部短窗 id（有序去重）。"""
    return [row["id"] for row in rows if is_clipped_frame(row, rail=rail, min_rail_samples=min_rail_samples)]


def validate_window_ids(rows, window_ids):
    """补报窗 id 必须属于本批次；返回去重后的有序列表，未知 id 抛 ValueError。"""
    if not window_ids:
        raise ValueError("A clipping report must name at least one affected short window.")
    known = {row["id"] for row in rows}
    unknown = [window_id for window_id in window_ids if window_id not in known]
    if unknown:
        raise ValueError(f"Unknown short-window ids: {unknown[:5]}")
    seen, ordered = set(), []
    for window_id in window_ids:
        if window_id not in seen:
            seen.add(window_id)
            ordered.append(window_id)
    return ordered


def windows_by_id(rows):
    return {row["id"]: row for row in rows}


# ---------------------------------------------------------------------------
# 参考中心拟合（带录音溯源），规则与 algorithm.evaluate 相同
# ---------------------------------------------------------------------------

def center_layout(rows, terms):
    """按原算法规则拟合每款型中心，并记录中心使用了哪些录音/参考铃。

    返回 ``(layout, features)``：layout[profile] 含未取整中心向量（np.ndarray）、
    参与拟合的窗 id/铃 id、整件留出的参考铃与留出窗 id。
    """
    references = defaultdict(list)
    features = {}
    for row in rows:
        mapped, _rms = transform(row, terms)
        features[row["id"]] = mapped
        if row["reading_kind"] == "reference":
            references[row["profile"]].append(row)

    layout = {}
    for profile, refs in references.items():
        bells = sorted({row["bell"] for row in refs})
        if len(bells) < 3:
            # 与 algorithm.evaluate 的结构校验一致；正常批次不会走到这里。
            continue
        holdout_bell = bells[-1]
        fit_rows = [row for row in refs if row["bell"] != holdout_bell]
        vectors = [features[row["id"]] for row in fit_rows if features[row["id"]] is not None]
        center = np.mean(vectors, axis=0) if vectors else np.zeros(1)
        held_out_ids = [row["id"] for row in refs if row["bell"] == holdout_bell]
        layout[profile] = {
            "center": center,
            "center_window_ids": [row["id"] for row in fit_rows if features[row["id"]] is not None],
            "center_bells": sorted({row["bell"] for row in fit_rows}),
            "holdout_bell": holdout_bell,
            "holdout_window_ids": held_out_ids,
        }
    return layout, features


def tainted_profiles(rows, terms, excluded_ids):
    """旧中心（用全部录音拟合）中，凡是拟合窗命中失效集的款型都算被污染。"""
    excluded = set(excluded_ids)
    baseline, _ = center_layout(rows, terms)
    return sorted(
        profile for profile, layout in baseline.items()
        if set(layout["center_window_ids"]) & excluded
    )


# ---------------------------------------------------------------------------
# 整件判音聚合
# ---------------------------------------------------------------------------

def bell_judgment_from_records(bell_rows, records_by_id):
    """把一件铃的若干短窗判音聚合为整件口径。

    有可用倒谱的窗全部 ``reference_match`` 才算正常；任一窗走音/弱音或
    根本没有可用倒谱，整件为待复听。
    """
    window_judgments = []
    usable_ids = []
    for row in bell_rows:
        record = records_by_id.get(row["id"])
        if record is None:
            continue
        has_vector = bool(record.get("cepstral_vector"))
        if has_vector:
            usable_ids.append(row["id"])
        status = JUDGMENT_NORMAL if has_vector and record.get("reason") == "reference_match" else JUDGMENT_PENDING
        window_judgments.append({
            "id": row["id"],
            "striker": row.get("striker"),
            "reason": record.get("reason"),
            "judgment": status,
            "reference_distance": record.get("reference_distance"),
            "rms": record.get("rms"),
        })
    has_clean = bool(bell_rows)
    has_usable = bool(usable_ids)
    if has_usable and all(item["judgment"] == JUDGMENT_NORMAL for item in window_judgments):
        judgment = JUDGMENT_NORMAL
    else:
        judgment = JUDGMENT_PENDING
    return {
        "window_judgments": window_judgments,
        "usable_window_ids": usable_ids,
        "judgment": judgment,
        "has_clean_window": has_clean,
    }


def classify_bells(rows, records_by_id, excluded_ids, gate_passed):
    """对批次内每件铃给出干净窗、判音与出库资格/等待原因。

    ``records_by_id`` 为本次口径下的逐窗结果（重算用剩余录音；原判用原发布记录）。
    """
    excluded = set(excluded_ids or ())
    grouped = defaultdict(list)
    meta = {}
    for row in rows:
        grouped[row["bell"]].append(row)
        meta[row["bell"]] = (row["profile"], row["reading_kind"])

    bells = []
    for bell in sorted(grouped):
        bell_rows = grouped[bell]
        profile, kind = meta[bell]
        all_ids = [row["id"] for row in bell_rows]
        invalid_ids = [wid for wid in all_ids if wid in excluded]
        clean_rows = [row for row in bell_rows if row["id"] not in excluded]
        clean_ids = [row["id"] for row in clean_rows]
        aggregation = bell_judgment_from_records(clean_rows, records_by_id)

        reasons = []
        if kind == "replica":
            if not gate_passed:
                reasons.append(WAIT_GATE_FAILED)
            if not clean_ids:
                reasons.append(WAIT_NO_CLEAN_WINDOW)
            elif not aggregation["usable_window_ids"]:
                reasons.append(WAIT_NO_USABLE_FEATURE)
            elif aggregation["judgment"] != JUDGMENT_NORMAL:
                reasons.append(WAIT_JUDGMENT_PENDING)

        eligible = (
            kind == "replica"
            and bool(gate_passed)
            and bool(clean_ids)
            and aggregation["judgment"] == JUDGMENT_NORMAL
        )
        bells.append({
            "bell": bell,
            "profile": profile,
            "kind": kind,
            "all_window_ids": all_ids,
            "invalid_window_ids": invalid_ids,
            "clean_window_ids": clean_ids,
            "usable_window_ids": aggregation["usable_window_ids"],
            # 回读口径：该铃判音实际纳入的干净短窗；有倒谱的窗另列 usable。
            "used_window_ids": clean_ids,
            "window_judgments": aggregation["window_judgments"],
            "judgment": aggregation["judgment"],
            "has_clean_window": bool(clean_ids),
            "outbound_eligible": eligible,
            "waiting_reasons": reasons,
        })
    return bells


# ---------------------------------------------------------------------------
# 重算放行
# ---------------------------------------------------------------------------

def _terms_params(terms):
    return SimpleNamespace(cepstral_terms=int(terms), excluded_window_ids=[])


def recompute(rows, terms, excluded_ids, *, threshold=GATE_THRESHOLD):
    """用剩余录音重算倒谱，返回重算放行快照（全部 JSON 可序列化）。"""
    excluded = validate_window_ids(rows, list(excluded_ids or [])) if excluded_ids else []
    excluded_set = set(excluded)
    active_rows = [row for row in rows if row["id"] not in excluded_set]

    # 数值口径直接复用原算法（内部同样剔除 excluded，但这里已先过滤，传空即可）。
    result = evaluate_cepstrum(active_rows, _terms_params(terms))
    records_by_id = {record["id"]: record for record in result["records"]}
    metric = float(result["metrics"][GATE_METRIC])
    gate_passed = metric >= float(threshold)

    active_layout, _ = center_layout(active_rows, terms)
    tainted = tainted_profiles(rows, terms, excluded_set)

    centers = {}
    for profile, vector in result["diagnostics"]["style_centers"].items():
        layout = active_layout.get(profile)
        centers[profile] = {
            "vector": vector,
            "window_ids": layout["center_window_ids"] if layout else [],
            "center_bells": layout["center_bells"] if layout else [],
            "holdout_bell": layout["holdout_bell"] if layout else None,
            "holdout_window_ids": layout["holdout_window_ids"] if layout else [],
            "refit_after_clipping": profile in tainted,
        }

    bells = classify_bells(rows, records_by_id, excluded_set, gate_passed)
    # classify_bells 需要看到全部行（含失效窗）以列全 all/invalid；
    # 逐窗记录只含剩余行，未参与重算的窗自然取不到记录。
    eligible = [bell["bell"] for bell in bells if bell["kind"] == "replica" and bell["outbound_eligible"]]
    waiting = [
        {"bell": bell["bell"], "profile": bell["profile"], "reasons": bell["waiting_reasons"]}
        for bell in bells if bell["kind"] == "replica" and not bell["outbound_eligible"]
    ]
    return {
        "method": "real_cepstral_short_window",
        "cepstral_terms": int(terms),
        "threshold": float(threshold),
        "excluded_window_ids": excluded,
        "total_window_count": len(rows),
        "remaining_window_count": len(active_rows),
        "metrics": result["metrics"],
        "gate": {"metric": GATE_METRIC, "value": metric, "threshold": float(threshold), "passed": gate_passed},
        "tainted_profiles": tainted,
        "centers": centers,
        "records": result["records"],
        "bells": bells,
        "eligible_bell_ids": eligible,
        "waiting_bells": waiting,
    }


def original_bell_classification(rows, original_records, *, gate_passed=True):
    """用已出库发布的原判记录还原整件判音（凭证保留的原判音依据）。"""
    records_by_id = {record["id"]: record for record in original_records}
    bells = classify_bells(rows, records_by_id, set(), gate_passed)
    return {bell["bell"]: bell for bell in bells}


# ---------------------------------------------------------------------------
# 补录复判与召回转换
# ---------------------------------------------------------------------------

def judge_frames(frame_rows, terms, center_layout_map, profile):
    """对补录短窗做一次实倒谱对照当前干净中心的复判。

    ``center_layout_map`` 为 ``center_layout`` 的返回（含 np 中心向量）。
    返回逐窗记录与整件 current_judgment。
    """
    records = []
    for row in frame_rows:
        mapped, rms = transform(row, terms)
        base = {
            "id": row["id"],
            "profile": row["profile"],
            "bell": row["bell"],
            "striker": row.get("striker"),
            "cepstrum_c1": None,
            "cepstral_vector": "",
            "closest_profile": None,
            "reference_distance": None,
            "rms": round(float(rms), 8),
        }
        if mapped is None:
            records.append({**base, "reason": "repeat_faint_capture", "judgment": JUDGMENT_PENDING})
            continue
        gaps = {
            candidate: float(np.linalg.norm(mapped - layout["center"]))
            for candidate, layout in center_layout_map.items()
        }
        closest = min(gaps, key=lambda candidate: (gaps[candidate], candidate))
        gap = gaps.get(profile)
        matched = closest == profile and gap is not None and gap <= DISTANCE_GATE
        reason = "reference_match" if matched else "compare_sustain_color"
        records.append({
            **base,
            "cepstrum_c1": round(float(mapped[0]), 8),
            "cepstral_vector": ",".join(f"{coef:.6f}" for coef in mapped),
            "closest_profile": closest,
            "reference_distance": round(gap, 8) if gap is not None else None,
            "reason": reason,
            "judgment": JUDGMENT_NORMAL if matched else JUDGMENT_PENDING,
        })
    usable = [record for record in records if record["cepstral_vector"]]
    judgment = (
        JUDGMENT_NORMAL
        if usable and all(record["judgment"] == JUDGMENT_NORMAL for record in records)
        else JUDGMENT_PENDING
    )
    return {"records": records, "judgment": judgment, "used_window_ids": [row["id"] for row in frame_rows]}


def recall_transition(*, previous_judgment, current_judgment):
    """只有 正常 -> 待复听 才召回；其余转换（含持续待复听、恢复正常）不召回。"""
    return (
        previous_judgment == JUDGMENT_NORMAL
        and current_judgment == JUDGMENT_PENDING
    )


# ---------------------------------------------------------------------------
# 并发次序时间线
# ---------------------------------------------------------------------------

def build_timeline(reports, confirmations):
    """把补报与出库确认按共享序号合并为统一办成次序。

    入参为存储层行字典（含 sequence）。返回按序号升序的事件列表，
    序号顺序由 service 层事务锁保证等于提交先后。
    """
    timeline = []
    for report in reports:
        timeline.append({
            "sequence": report["sequence"],
            "kind": "clipping_report",
            "resource_id": str(report["id"]),
            "window_ids": report.get("window_ids", []),
            "created_at": report.get("created_at"),
        })
    for confirmation in confirmations:
        timeline.append({
            "sequence": confirmation["sequence"],
            "kind": "outbound_confirmation",
            "resource_id": str(confirmation["id"]),
            "bell_ids": confirmation.get("bell_ids", []),
            "created_at": confirmation.get("created_at"),
        })
    return sorted(timeline, key=lambda item: (item["sequence"], item["kind"]))
