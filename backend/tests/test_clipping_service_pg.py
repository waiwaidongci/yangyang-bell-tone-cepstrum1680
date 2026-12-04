"""Service-layer integration tests against a real PostgreSQL.

Skipped automatically when no database is reachable (the benchmark's domain-only
test environments use fake drivers). Runs the same transactional rules as the
HTTP E2E, including concurrent report/confirmation ordering.
"""
import os
import time
import unittest
import uuid

import psycopg

from src.domain.fixture import sample_rows


def _database_url():
    return os.getenv("DATABASE_URL", "postgresql://lab@127.0.0.1:5439/lab")


def _db_available():
    try:
        connection = psycopg.connect(_database_url(), connect_timeout=2)
        connection.close()
        return True
    except Exception:
        return False


@unittest.skipUnless(_db_available(), "PostgreSQL is not reachable; service integration tests skipped.")
class ClippingServicePgTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from src.database import pool, migrate
        from src.security import password_digest

        pool.open(wait=True)
        migrate()
        cls.pool = pool
        cls.actor = uuid.uuid4()
        with pool.connection() as conn:
            conn.execute(
                "INSERT INTO users(id, username, role, password_hash) VALUES (%s,%s,'analyst',%s) "
                "ON CONFLICT(username) DO NOTHING",
                (cls.actor, f"pytest-clip-{cls.actor.hex[:12]}", password_digest("pytest-password-2026!")),
            )
            conn.commit()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.pool.close()
        except Exception:
            pass

    def _approved_run(self, tag):
        from src.domain.fixture import sample_rows
        from src.routes.reviews import ReviewInput
        from src.schemas.datasets import DatasetInput
        from src.schemas.runs import RunInput
        from src.services import compute, datasets as dataset_service, publication
        from src.models import runs as runs_model

        name = f"pytest-clip-{tag}-{uuid.uuid4().hex[:10]}.json"
        dataset = dataset_service.ingest(DatasetInput(name=name, rows=sample_rows()), self.actor)
        run, _created = runs_model.submit(
            RunInput(dataset_id=dataset["id"]), self.actor, f"pytest-key-{uuid.uuid4().hex}"
        )
        run_id = run["id"]
        for _ in range(40):
            detail = runs_model.detail(run_id)
            if detail["state"] in ("succeeded", "failed"):
                break
            try:
                compute.process_one()
            except Exception:
                pass
            time.sleep(0.25)
        detail = runs_model.detail(run_id)
        self.assertEqual(detail["state"], "succeeded", detail.get("failure"))
        publication.decide(
            run_id, self.actor,
            ReviewInput(verdict="approve", note="pytest clipping workflow approval note"),
        )
        return run_id

    def _frames(self, bell, profile, ids, faint=False):
        frames = []
        for index, wid in enumerate(ids):
            if faint:
                values = [0.001] * 32
            else:
                import math
                values = [
                    round(math.sin(i * 0.7 + index * 0.1) * math.exp(-i / 20) + 0.02, 6)
                    for i in range(1, 33)
                ]
            frames.append({
                "id": wid, "profile": profile, "bell": bell, "striker": "felt_small",
                "reading_kind": "replica",
                **{f"x{i:02d}": value for i, value in enumerate(values, 1)},
            })
        return frames

    def test_full_report_recompute_outbound_recall_flow(self):
        from src.schemas.clipping import (
            ClippingReportInput, OutboundConfirmInput, SupplementaryRecordingInput,
        )
        from src.services import clipping as service

        run_id = self._approved_run("flow")
        report = service.file_report(
            run_id,
            ClippingReportInput(window_ids=["strike-022", "strike-023", "strike-024", "strike-001"],
                                note="pytest clipping report"),
            self.actor,
        )
        self.assertEqual(report["sequence"], 1)
        self.assertEqual(report["tainted_profiles"], ["short"])

        recomputation = service.recompute_release(run_id, self.actor)
        snapshot = recomputation["snapshot"]
        self.assertTrue(snapshot["gate"]["passed"])
        self.assertIn("rep-0-0", snapshot["eligible_bell_ids"])
        self.assertTrue(any(w["bell"] == "rep-0-1" and w["reasons"] == ["no_clean_window"]
                            for w in snapshot["waiting_bells"]))

        confirmation = service.confirm_outbound(
            run_id,
            OutboundConfirmInput(bell_ids=["rep-0-0", "rep-0-1"]),
            self.actor,
        )
        self.assertEqual(confirmation["sequence"], 2)
        self.assertEqual(confirmation["basis"], "recomputed")
        confirmed = {event["bell"]: event for event in confirmation["confirmed"]}
        self.assertIn("rep-0-0", confirmed)
        self.assertEqual(confirmed["rep-0-0"]["used_window_ids"],
                         ["strike-019", "strike-020", "strike-021"])
        self.assertEqual([item["bell"] for item in confirmation["waiting"]], ["rep-0-1"])

        supplement = service.submit_supplementary(
            run_id,
            SupplementaryRecordingInput(
                bell="rep-0-0", profile="short",
                rows=self._frames("rep-0-0", "short", ["pytest-supp-faint-1"], faint=True),
            ),
            self.actor,
        )
        self.assertEqual(supplement["rejudgment"]["previous_judgment"], "normal")
        self.assertEqual(supplement["rejudgment"]["current_judgment"], "pending_relisten")
        self.assertIsNotNone(supplement["recall"])
        self.assertEqual(supplement["recall"]["used_window_ids"], ["pytest-supp-faint-1"])

        readback = service.bell_readback(run_id, "rep-0-0")
        self.assertEqual(readback["current_state"], "recalled")
        self.assertEqual(readback["release_evidence"][0]["used_window_ids"],
                         ["strike-019", "strike-020", "strike-021"])
        self.assertEqual(readback["recall_evidence"][0]["used_window_ids"], ["pytest-supp-faint-1"])

    def test_concurrent_ordering_is_linearized_by_sequence(self):
        import concurrent.futures
        from src.schemas.clipping import ClippingReportInput, OutboundConfirmInput
        from src.services import clipping as service

        run_id = self._approved_run("race")
        groups = [
            ["rep-0-0", "rep-0-5"], ["rep-0-7", "rep-0-9"], ["rep-0-12", "rep-1-0"],
            ["rep-1-5", "rep-1-7"], ["rep-1-9", "rep-1-12"],
            ["rep-2-0", "rep-2-5", "rep-2-7"],
        ]

        def report(windows):
            return service.file_report(
                run_id, ClippingReportInput(window_ids=windows, note="race report"), self.actor)

        def confirm(bells):
            return service.confirm_outbound(
                run_id, OutboundConfirmInput(bell_ids=bells), self.actor)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            futures = [
                executor.submit(report, ["strike-001", "strike-061", "strike-121"]),
                executor.submit(report, ["strike-025", "strike-026", "strike-027"]),
                *[executor.submit(confirm, group) for group in groups],
            ]
            results = [future.result() for future in concurrent.futures.as_completed(futures)]

        overview = service.overview(run_id)
        sequences = sorted(item["sequence"] for item in overview["ordering"])
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))
        report_sequences = {report["sequence"] for report in overview["reports"]}
        for event in overview["outbound_events"]:
            earlier_reports = [seq for seq in report_sequences if seq < event["sequence"]]
            if not earlier_reports:
                self.assertEqual(event["basis"], "original")
                self.assertEqual(event["report_watermark"], 0)
            else:
                self.assertEqual(event["basis"], "recomputed")
                self.assertEqual(event["report_watermark"], max(earlier_reports))
            self.assertEqual(event["judgment"], "normal")

    def test_unknown_window_and_unapproved_run_rejected(self):
        from src.schemas.clipping import ClippingReportInput
        from src.services import clipping as service
        from src.errors import Problem

        run_id = self._approved_run("errors")
        with self.assertRaises(Problem) as ctx:
            service.file_report(run_id, ClippingReportInput(window_ids=["ghost-window"]), self.actor)
        self.assertEqual(ctx.exception.code, "unknown_window")

        # 一个已成功但未审批的 run 不允许进入削顶流程。
        from src.schemas.datasets import DatasetInput
        from src.schemas.runs import RunInput
        from src.services import compute, datasets as dataset_service
        from src.models import runs as runs_model
        dataset = dataset_service.ingest(
            DatasetInput(name=f"pytest-clip-unapproved-{uuid.uuid4().hex[:10]}.json",
                         rows=sample_rows()), self.actor)
        run, _ = runs_model.submit(RunInput(dataset_id=dataset["id"]), self.actor,
                                   f"pytest-key-{uuid.uuid4().hex}")
        for _ in range(40):
            detail = runs_model.detail(run["id"])
            if detail["state"] in ("succeeded", "failed"):
                break
            try:
                compute.process_one()
            except Exception:
                pass
            time.sleep(0.25)
        with self.assertRaises(Problem) as ctx:
            service.file_report(run["id"], ClippingReportInput(window_ids=["strike-001"]), self.actor)
        self.assertEqual(ctx.exception.code, "release_not_approved")


if __name__ == "__main__":
    unittest.main()
