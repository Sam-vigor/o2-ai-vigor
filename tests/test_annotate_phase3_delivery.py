"""Phase 3 offline E2E tests for annotate Module 5 (cli_annotate) with fake infer + fake VLM."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from engine.official import contracts
from runtime.annotate.cli_annotate import run_annotate_cli
from tests.test_paths import (
    ANNOTATE_SAMPLE_DIR as SAMPLE_DIR,
    BASELINE_BUILD_DIR as BUILD_DIR,
    REPO_ROOT,
    has_baseline_build,
    has_data_pack,
)

TASKS = SAMPLE_DIR / "inputs" / "tasks.jsonl"
TARGETS = SAMPLE_DIR / "inputs" / "targets.jsonl"
GOLD = SAMPLE_DIR / "references" / "annotation_gold.jsonl"


class _BBoxAwareFakeVLM:
    """Picks the candidate with the highest IoU against gold to emulate a perfect grounding agent."""

    def __init__(self, gold_by_target_text: dict[str, dict[str, Any]]) -> None:
        self.gold = gold_by_target_text

    def chat_json(self, messages: list[dict[str, Any]], temperature: float = 0.0, slot_name: str = "") -> tuple[str, dict[str, Any]]:
        del temperature, slot_name
        text = messages[1]["content"][0]["text"]
        cands = json.loads(text.split("\n")[2])
        gold = next(g for k, g in self.gold.items() if k in text)
        pool = self._pool  # set by test
        best = max(pool, key=lambda c: contracts.iou(c["bbox"], gold["expected_bbox"]))
        del cands
        return json.dumps(
            {
                "selected_cids": [best["cid"]],
                "raw_value": gold["expected_value"],
                "visual_readability": "unreadable" if gold["expected_value"] is None else "readable",
                "target_kind": "full_field_line",
                "fallback_bbox": None,
            },
            ensure_ascii=False,
        ), {}

    def chat_vision_json(self, prompt: str, image_rgb: Any, temperature: float = 0.0, slot_name: str = "") -> tuple[str, dict[str, Any]]:
        raise AssertionError("No confusable-char verification expected for public samples")


@unittest.skipUnless(has_data_pack() and has_baseline_build(), "Requires external data pack and sealed baseline build")
class TestAnnotatePhase3Delivery(unittest.TestCase):
    def test_e2e_offline_and_upstream_failure_isolation(self) -> None:
        gold_rows = contracts.read_rows(GOLD, missing_ok=False)
        labels = {g["audit_unit_id"]: g["expected_label"] for g in gold_rows}
        failing_uid = gold_rows[2]["audit_unit_id"]

        def fake_infer(raw_task: dict[str, Any], *_a: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            uid = raw_task["audit_unit_id"]
            if uid == failing_uid:
                return (
                    {"execution_status": "error", "label": None, "error_code": "ERR_SIM"},
                    {"error_envelope": {"error_class": "PerceptionToolError", "error_code": "ERR_SIM",
                                        "stage": "infer", "retryable": False, "message": "sim"}},
                )
            return ({"execution_status": "completed", "label": labels[uid], "trace_id": "t"}, {"visual_outputs": []})

        # Wire fake VLM so it sees the pool of the material it is grounding
        import runtime.annotate.cli_annotate as cli

        orig_ground = cli.ground_target_with_som
        fake_vlm = _BBoxAwareFakeVLM({})

        def ground_spy(target_row, som_pool, image, vlm_client):  # type: ignore[no-untyped-def]
            g = next(x for x in gold_rows if x["annotation_id"] == target_row["annotation_id"])
            fake_vlm.gold = {target_row["target"]: g}
            fake_vlm._pool = som_pool["candidates"]
            return orig_ground(target_row, som_pool, image, vlm_client)

        cli.ground_target_with_som = ground_spy
        try:
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "annotations.jsonl"
                summary = run_annotate_cli(
                    TASKS, TARGETS, BUILD_DIR, out,
                    vlm_client=fake_vlm, use_deepseek=False, verify_hashes=False, infer_runner=fake_infer,
                )
                self.assertEqual(summary["annotated_count"], 2)
                self.assertEqual(summary["error_count"], 1)
                rows = contracts.read_rows(out, missing_ok=False)
                errors = json.loads(Path(str(out) + ".errors.json").read_text(encoding="utf-8"))
                self.assertTrue(Path(str(out) + ".trace.jsonl").is_file())
                # Upstream failure must NOT be faked as an unreadable row
                self.assertNotIn(failing_uid, {r["audit_unit_id"] for r in rows})
                self.assertEqual(errors[0]["audit_unit_id"], failing_uid)
                tasks = {t["audit_unit_id"]: t for t in contracts.read_rows(TASKS, False)}
                targets = {t["annotation_id"]: t for t in contracts.read_rows(TARGETS, False)}
                gold = {g["annotation_id"]: g for g in gold_rows}
                for r in rows:
                    self.assertEqual(contracts.annotation_errors(r, targets[r["annotation_id"]], tasks[r["audit_unit_id"]]), [])
                    g = gold[r["annotation_id"]]
                    self.assertEqual(r["status"], g["expected_status"])
                    self.assertEqual(r["label"], g["expected_label"])
                    self.assertGreaterEqual(contracts.iou(r["bbox"], g["expected_bbox"]), 0.5)
        finally:
            cli.ground_target_with_som = orig_ground


if __name__ == "__main__":
    unittest.main()
