"""Phase 1 unit tests for annotate Modules 1 & 2 (context_loader + som_pool)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np

from engine.official import contracts
from runtime.annotate.context_loader import (
    load_and_validate_targets,
    resolve_unit_infer_contexts,
)
from runtime.annotate.som_pool import (
    build_som_candidate_pool,
    detect_solid_gray_occlusions,
    snap_bbox_to_foreground,
)
from runtime.vision.media_io import load_material_image
from runtime.vision.pipeline import run_visual_toolbox
from tests.test_paths import (
    ANNOTATE_SAMPLE_DIR as SAMPLE_DIR,
    BASELINE_BUILD_DIR as BUILD_DIR,
    REPO_ROOT,
    has_baseline_build,
    has_data_pack,
)

SAMPLE_TASKS = SAMPLE_DIR / "inputs" / "tasks.jsonl"
SAMPLE_TARGETS = SAMPLE_DIR / "inputs" / "targets.jsonl"
SAMPLE_GOLD = SAMPLE_DIR / "references" / "annotation_gold.jsonl"


@unittest.skipUnless(has_data_pack() and has_baseline_build(), "Requires external data pack and sealed baseline build")
class TestAnnotatePhase1Base(unittest.TestCase):
    def test_load_and_validate_targets_and_error_isolation(self) -> None:
        tasks_by_id, valid_targets, init_errors = load_and_validate_targets(SAMPLE_TASKS, SAMPLE_TARGETS)
        self.assertEqual(len(tasks_by_id), 3)
        self.assertEqual(len(valid_targets), 3)
        self.assertEqual(init_errors, [])

        with tempfile.TemporaryDirectory() as td:
            bad_targets = Path(td) / "bad_targets.jsonl"
            orig_lines = SAMPLE_TARGETS.read_text(encoding="utf-8").strip().splitlines()
            first = json.loads(orig_lines[0])
            dup = dict(first)
            bad_page = dict(first, annotation_id="bad-page", page_index=True)
            bad_uid = dict(first, annotation_id="bad-uid", audit_unit_id="u_nonexistent")
            bad_targets.write_text(
                "\n".join(
                    [
                        orig_lines[0],
                        json.dumps(dup, ensure_ascii=False),
                        json.dumps(bad_page, ensure_ascii=False),
                        json.dumps(bad_uid, ensure_ascii=False),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            _, valid2, errs2 = load_and_validate_targets(SAMPLE_TASKS, bad_targets)
            self.assertEqual(len(valid2), 1)
            self.assertEqual(len(errs2), 3)
            self.assertTrue(all(e["error_code"] == "ERR_TARGET_CONTRACT_INVALID" for e in errs2))

    def test_som_pool_public_samples_iou_and_solid_gray_merge(self) -> None:
        tasks_by_id, valid_targets, _ = load_and_validate_targets(SAMPLE_TASKS, SAMPLE_TARGETS)
        gold_by_id = {g["annotation_id"]: g for g in contracts.read_rows(SAMPLE_GOLD, missing_ok=False)}

        for target in valid_targets:
            aid = target["annotation_id"]
            task = tasks_by_id[target["audit_unit_id"]]
            mat = next(
                m
                for m in task["materials"]
                if m["material_id"] == target["material_id"] and m["page_index"] == target["page_index"]
            )
            abs_path = SAMPLE_TASKS.parent / mat["relative_path"]
            img = load_material_image(abs_path, mat["media_type"], mat["page_index"], mat["material_id"])
            vo = run_visual_toolbox(
                {
                    "material_id": mat["material_id"],
                    "page_index": mat["page_index"],
                    "media_type": mat["media_type"],
                    "role": mat["role"],
                    "abs_path": str(abs_path),
                },
                requested_tools={"ocr", "occlusion", "label_box"},
            )
            pool = build_som_candidate_pool(img, vo, mat["material_id"], mat["page_index"])
            self.assertTrue(pool["som_image_bytes"].startswith(b"\x89PNG"))
            self.assertGreaterEqual(len(pool["candidates"]), 2)

            if aid == "public-annotation-2":
                solid = detect_solid_gray_occlusions(img)
                self.assertGreaterEqual(len(solid), 1, "Expected solid gray occlusion block on sample 2")
                merged = [c for c in pool["candidates"] if c["kind"] == "merged_occluded_line"]
                self.assertGreaterEqual(len(merged), 1, "Expected merged_occluded_line candidate on sample 2")

            gold_bbox = gold_by_id[aid]["expected_bbox"]
            best_iou = max(contracts.iou(c["bbox"], gold_bbox) for c in pool["candidates"])
            print(f"[{aid}] best_iou={best_iou:.4f}")
            self.assertGreaterEqual(best_iou, 0.75, f"{aid} best candidate IoU={best_iou:.4f} < 0.75")

    def test_resolve_unit_infer_contexts_intercepts_upstream_error(self) -> None:
        tasks_by_id, valid_targets, _ = load_and_validate_targets(SAMPLE_TASKS, SAMPLE_TARGETS)
        needed = {t["audit_unit_id"] for t in valid_targets}
        first_uid = sorted(needed)[0]
        calls: list[str] = []

        def fake_infer(raw_task: dict[str, Any], *_args: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            uid = raw_task["audit_unit_id"]
            calls.append(uid)
            if uid == first_uid:
                return (
                    {
                        "audit_unit_id": uid,
                        "execution_status": "error",
                        "label": None,
                        "error_code": "ERR_SIMULATED_UPSTREAM",
                        "reason": "模拟上游 infer 故障",
                    },
                    {
                        "error_envelope": {
                            "error_class": "PerceptionToolError",
                            "error_code": "ERR_SIMULATED_UPSTREAM",
                            "stage": "infer.perception",
                            "retryable": False,
                            "message": "模拟上游 infer 故障",
                        }
                    },
                )
            return (
                {
                    "audit_unit_id": uid,
                    "execution_status": "completed",
                    "label": "pass",
                    "artifact_version": "v1.0.0-test",
                },
                {"visual_outputs": [], "error_envelope": None},
            )

        unit_contexts, failed_units, _ = resolve_unit_infer_contexts(
            tasks_by_id=tasks_by_id,
            needed_unit_ids=needed,
            input_dir=SAMPLE_TASKS.parent,
            build_dir=BUILD_DIR,
            use_deepseek=False,
            verify_hashes=False,
            infer_runner=fake_infer,
        )
        self.assertEqual(len(calls), len(needed))
        self.assertIn(first_uid, failed_units)
        self.assertNotIn(first_uid, unit_contexts)
        self.assertEqual(failed_units[first_uid]["error_code"], "ERR_SIMULATED_UPSTREAM")
        self.assertEqual(len(unit_contexts), len(needed) - 1)
        for ctx in unit_contexts.values():
            self.assertEqual(ctx["global_label"], "pass")
            self.assertEqual(ctx["compiled_rule"].get("rule_id"), "B001")

    def test_snap_bbox_to_foreground(self) -> None:
        img = np.full((200, 400, 3), 255, dtype=np.uint8)
        img[60:100, 100:200] = (40, 40, 40)
        snapped = snap_bbox_to_foreground(img, [0.20, 0.25, 0.55, 0.55])
        self.assertTrue(contracts.bbox_ok(snapped))
        self.assertGreaterEqual(contracts.iou(snapped, [0.25, 0.30, 0.50, 0.50]), 0.85)


if __name__ == "__main__":
    unittest.main()
