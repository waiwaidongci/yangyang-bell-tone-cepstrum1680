"""削顶补报/重算/出库/召回的纯领域规则测试（不依赖 PostgreSQL/Redis）。"""
import unittest

from src.domain import clipping
from src.domain.fixture import sample_rows
from src.domain.contract import Parameters


def clip_rows(rows, window_ids):
    """把指定短窗的采样顶到 ±3 幅值轨，模拟削顶。"""
    mutated = [dict(row) for row in rows]
    by_id = {row["id"]: row for row in mutated}
    for window_id in window_ids:
        row = by_id[window_id]
        for index, key in enumerate(clipping.FIELDS, 1):
            row[key] = 3.0 if index % 2 else -3.0
    return mutated


class ClippingDetectionTests(unittest.TestCase):
    def test_clean_fixture_has_no_clipping(self):
        self.assertEqual(clipping.detect_clipped_window_ids(sample_rows()), [])

    def test_rail_frames_detected(self):
        rows = sample_rows()
        flagged = clipping.detect_clipped_window_ids(clip_rows(rows, ["strike-022", "strike-001"]))
        self.assertIn("strike-022", flagged)
        self.assertIn("strike-001", flagged)

    def test_report_ids_must_belong_to_batch(self):
        rows = sample_rows()
        with self.assertRaises(ValueError):
            clipping.validate_window_ids(rows, ["strike-001", "ghost-9"])
        self.assertEqual(
            clipping.validate_window_ids(rows, ["strike-002", "strike-002", "strike-003"]),
            ["strike-002", "strike-003"],
        )


class RecomputeTests(unittest.TestCase):
    def setUp(self):
        self.rows = sample_rows()
        # rep-0-1 的三件窗全部削顶；short 款型中心拟合窗 strike-001 削顶。
        self.excluded = ["strike-022", "strike-023", "strike-024", "strike-001"]
        self.snapshot = clipping.recompute(self.rows, Parameters().cepstral_terms, self.excluded)

    def test_gate_still_uses_original_threshold(self):
        gate = self.snapshot["gate"]
        self.assertEqual(gate["metric"], "reference_holdout_accuracy")
        self.assertEqual(gate["threshold"], 0.85)
        self.assertTrue(gate["passed"])
        self.assertGreaterEqual(gate["value"], 0.85)

    def test_tainted_center_refit_without_excluded_windows(self):
        self.assertEqual(self.snapshot["tainted_profiles"], ["short"])
        center = self.snapshot["centers"]["short"]
        self.assertTrue(center["refit_after_clipping"])
        self.assertNotIn("strike-001", center["window_ids"])
        # 原 short 中心用 12 个非留出参考窗，剔除 1 个后剩 11 个。
        self.assertEqual(len(center["window_ids"]), 11)
        # 未被污染的款型中心照常拟合。
        self.assertFalse(self.snapshot["centers"]["rounded"]["refit_after_clipping"])

    def test_all_clipped_bell_waits_without_clean_window(self):
        bell = next(b for b in self.snapshot["bells"] if b["bell"] == "rep-0-1")
        self.assertEqual(bell["invalid_window_ids"], ["strike-022", "strike-023", "strike-024"])
        self.assertEqual(bell["clean_window_ids"], [])
        self.assertFalse(bell["has_clean_window"])
        self.assertFalse(bell["outbound_eligible"])
        self.assertEqual(bell["waiting_reasons"], [clipping.WAIT_NO_CLEAN_WINDOW])
        self.assertIn("rep-0-1", [w["bell"] for w in self.snapshot["waiting_bells"]])

    def test_untouched_normal_bell_still_eligible_with_used_recordings(self):
        bell = next(b for b in self.snapshot["bells"] if b["bell"] == "rep-0-0")
        self.assertEqual(bell["judgment"], clipping.JUDGMENT_NORMAL)
        self.assertTrue(bell["outbound_eligible"])
        self.assertEqual(bell["waiting_reasons"], [])
        self.assertEqual(bell["used_window_ids"], ["strike-019", "strike-020", "strike-021"])
        self.assertIn("rep-0-0", self.snapshot["eligible_bell_ids"])

    def test_gate_failure_blocks_every_replica_bell(self):
        # 用高于实际准确率（1.0）的门槛模拟批次未过原门槛的情形。
        snapshot = clipping.recompute(self.rows, 6, self.excluded, threshold=1.01)
        self.assertFalse(snapshot["gate"]["passed"])
        good = next(b for b in snapshot["bells"] if b["bell"] == "rep-0-0")
        self.assertFalse(good["outbound_eligible"])
        self.assertIn(clipping.WAIT_GATE_FAILED, good["waiting_reasons"])

    def test_unknown_excluded_id_rejected(self):
        with self.assertRaises(ValueError):
            clipping.recompute(self.rows, 6, ["not-a-window"])


class OriginalBasisTests(unittest.TestCase):
    def test_original_classification_keeps_full_windows(self):
        from src.domain.algorithm import evaluate
        result = evaluate(sample_rows(), Parameters())
        by_bell = clipping.original_bell_classification(sample_rows(), result["records"])
        bell = by_bell["rep-0-0"]
        self.assertEqual(bell["used_window_ids"], ["strike-019", "strike-020", "strike-021"])
        self.assertEqual(bell["judgment"], clipping.JUDGMENT_NORMAL)
        self.assertTrue(bell["outbound_eligible"])
        # 原始数据中故意走音/弱音的铃在原判口径下也不是正常。
        pending = [b["bell"] for b in by_bell.values()
                   if b["kind"] == "replica" and b["judgment"] == clipping.JUDGMENT_PENDING]
        self.assertIn("rep-0-2", pending)


class SupplementaryJudgmentTests(unittest.TestCase):
    def setUp(self):
        self.rows = sample_rows()
        layout, _ = clipping.center_layout(self.rows, 6)
        self.layout = layout

    def _frame(self, wid, profile="short", bell="rep-x", faint=False):
        values = [0.001] * 32 if faint else [
            __import__("math").sin(i * 0.7 + 0.0) * __import__("math").exp(-i / 20) + 0.02
            for i in range(1, 33)
        ]
        return {"id": wid, "profile": profile, "bell": bell, "striker": "felt_small",
                "reading_kind": "replica", **{f"x{i:02d}": v for i, v in enumerate(values, 1)}}

    def test_faint_supplement_is_pending(self):
        judged = clipping.judge_frames([self._frame("supp-faint", faint=True)], 6, self.layout, "short")
        self.assertEqual(judged["judgment"], clipping.JUDGMENT_PENDING)
        self.assertEqual(judged["records"][0]["reason"], "repeat_faint_capture")
        self.assertEqual(judged["used_window_ids"], ["supp-faint"])

    def test_tonal_supplement_judged(self):
        judged = clipping.judge_frames([self._frame("supp-good")], 6, self.layout, "short")
        self.assertIn(judged["records"][0]["reason"], ("reference_match", "compare_sustain_color"))
        self.assertIn(judged["judgment"], ("normal", "pending_relisten"))

    def test_recall_transition_only_normal_to_pending(self):
        t = clipping.recall_transition
        self.assertTrue(t(previous_judgment=clipping.JUDGMENT_NORMAL,
                           current_judgment=clipping.JUDGMENT_PENDING))
        self.assertFalse(t(previous_judgment=clipping.JUDGMENT_NORMAL,
                            current_judgment=clipping.JUDGMENT_NORMAL))
        self.assertFalse(t(previous_judgment=clipping.JUDGMENT_PENDING,
                            current_judgment=clipping.JUDGMENT_PENDING))
        self.assertFalse(t(previous_judgment=clipping.JUDGMENT_PENDING,
                            current_judgment=clipping.JUDGMENT_NORMAL))


class TimelineTests(unittest.TestCase):
    def test_timeline_merges_by_shared_sequence(self):
        reports = [{"id": "r1", "sequence": 2, "window_ids": ["a"], "created_at": None}]
        confirmations = [{"id": "c1", "sequence": 1, "bell_ids": ["b"], "created_at": None}]
        timeline = clipping.build_timeline(reports, confirmations)
        self.assertEqual([item["sequence"] for item in timeline], [1, 2])
        self.assertEqual(timeline[0]["kind"], "outbound_confirmation")
        self.assertEqual(timeline[1]["kind"], "clipping_report")


if __name__ == "__main__":
    unittest.main()
