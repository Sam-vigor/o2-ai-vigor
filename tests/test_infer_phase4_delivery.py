"""Unit & fault-injection tests for infer Phase 4 (Modules 6 & 7 + CLI)."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from engine.capabilities import resolve_capability
from engine.official import contracts
from runtime.cli_infer import run_infer_cli
from runtime.evidence_assembler import assemble_evidence_chain, format_reason_and_code
from runtime.exceptions import ArtifactBindingError, OutputContractError
from runtime.guard_and_io import (
    build_error_prediction,
    validate_and_repair_prediction,
)
from tests.test_paths import BASELINE_BUILD_DIR, REPO_ROOT, has_baseline_build


class TestInferPhase4DeliveryAndGuard(unittest.TestCase):
    def test_1_pitfall1_visual_evidence_required_fallback(self) -> None:
        raw_task = {
            "audit_unit_id": "u_r060",
            "sample_id": "s_r060",
            "rule_id": "R060",
            "rule_version": "3.0",
            "review_date": "2026-06-15",
            "metadata": {"package_longest_edge_mm": 35},
            "materials": [
                {
                    "material_id": "m_tag",
                    "role": "tag_photos",
                    "relative_path": "assets/s/p.png",
                    "media_type": "image/png",
                    "page_index": 1,
                }
            ],
        }
        verdict = {
            "label": "ambiguous",
            "applicability": "applicable",
            "reason_code": "rule_semantic_gap_clarification",
            "reason_summary": "附签上可见型号，原文未定义较小尺寸阈值\n需澄清",
            "matched_source_quotes": ["本规则及任务附件未定义“较小”的尺寸范围或判别方法。"],
            "decisive_fact_refs": [],  # Empty refs!
        }
        ev = assemble_evidence_chain(verdict, None, raw_task, resolve_capability)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["material_id"], "m_tag")
        self.assertEqual(ev[0]["page_index"], 1)

        reason, rcode = format_reason_and_code(verdict)
        self.assertNotIn("\n", reason)
        self.assertEqual(rcode, "rule_semantic_gap_clarification")

        pred = {
            "audit_unit_id": "u_r060",
            "rule_id": "R060",
            "rule_version": "3.0",
            "execution_status": "completed",
            "label": "ambiguous",
            "applicability": "applicable",
            "reason_code": rcode,
            "reason": reason,
            "evidence": ev,
            "artifact_version": "v1.0.0-abc",
            "trace_id": "tr-1",
            "latency_ms": 12.5,
            "cost_units": None,
        }
        self.assertEqual(contracts.prediction_errors(pred, raw_task, "v1.0.0-abc"), [])

    def test_2_pitfall2_pre_load_error_prediction_and_self_repair(self) -> None:
        raw_task = {
            "audit_unit_id": "u_err",
            "sample_id": "s_err",
            "rule_id": "B001",
            "rule_version": "9.9",
            "review_date": "2026-06-15",
            "metadata": {},
            "materials": [
                {
                    "material_id": "m1",
                    "role": "package_photos",
                    "relative_path": "assets/s/p.png",
                    "media_type": "image/png",
                    "page_index": 1,
                }
            ],
        }
        exc = ArtifactBindingError("找不到 B001@9.9", error_code="ERR_ARTIFACT_RULE_VERSION_NOT_FOUND")
        err_row, env = build_error_prediction(raw_task, exc, None, "tr-err", 5.0)
        self.assertEqual(err_row["execution_status"], "error")
        self.assertIsNone(err_row["label"])
        self.assertEqual(err_row["artifact_version"], "unloaded")
        self.assertEqual(contracts.prediction_errors(err_row, raw_task, "unloaded"), [])
        self.assertEqual(env["error_class"], "ArtifactBindingError")
        self.assertTrue(env["dag_traceable"])

        # Self-repair removes duplicate evidence & bad bbox while keeping label unchanged
        flawed = {
            "audit_unit_id": "u_err",
            "rule_id": "B001",
            "rule_version": "9.9",
            "execution_status": "completed",
            "label": "pass",
            "applicability": "applicable",
            "reason_code": "ok",
            "reason": "ok",
            "evidence": [
                {"material_id": "m1", "page_index": 1, "fact": "f1", "bbox": [0.9, 0.1, 0.2, 0.5]},
                {"material_id": "m1", "page_index": 1, "fact": "f1", "bbox": [0.9, 0.1, 0.2, 0.5]},
            ],
            "artifact_version": "v1",
            "trace_id": "tr-2",
            "latency_ms": 1.0,
            "cost_units": None,
        }
        repaired = validate_and_repair_prediction(flawed, raw_task, "v1")
        self.assertEqual(len(repaired["evidence"]), 1)
        self.assertNotIn("bbox", repaired["evidence"][0])
        self.assertEqual(repaired["label"], "pass")

        # Unrepairable wrong label raises OutputContractError
        unrepairable = dict(repaired)
        unrepairable["label"] = "maybe"
        with self.assertRaises(OutputContractError):
            validate_and_repair_prediction(unrepairable, raw_task, "v1")

    @unittest.skipUnless(has_baseline_build(), "Requires sealed baseline build")
    def test_3_cli_infer_fault_isolation_batch(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="o2_infer_fault_"))
        try:
            in_jsonl = tmp / "inputs.jsonl"
            out_jsonl = tmp / "preds.jsonl"
            tasks = [
                # Task 1: B001 not_applicable short-circuit (zero vision, valid completed!)
                {
                    "audit_unit_id": "u_na",
                    "sample_id": "s_na",
                    "rule_id": "B001",
                    "rule_version": "3.0",
                    "review_date": "2026-06-15",
                    "metadata": {"market": "Q", "category": "台扇"},
                    "materials": [],
                },
                # Task 2: Missing image -> MediaIOError -> compliant error row
                {
                    "audit_unit_id": "u_missing_img",
                    "sample_id": "s_mi",
                    "rule_id": "R001",
                    "rule_version": "3.0",
                    "review_date": "2026-06-15",
                    "metadata": {},
                    "materials": [
                        {
                            "material_id": "m_miss",
                            "role": "package_photos",
                            "relative_path": "assets/missing.png",
                            "media_type": "image/png",
                            "page_index": 1,
                        }
                    ],
                },
                # Task 3: Unknown rule version -> ArtifactBindingError -> compliant error row
                {
                    "audit_unit_id": "u_bad_ver",
                    "sample_id": "s_bv",
                    "rule_id": "B001",
                    "rule_version": "9.9",
                    "review_date": "2026-06-15",
                    "metadata": {},
                    "materials": [],
                },
            ]
            in_jsonl.write_text(
                "\n".join(json.dumps(t, ensure_ascii=False) for t in tasks) + "\n",
                encoding="utf-8",
            )

            summary = run_infer_cli(
                input_path=in_jsonl,
                artifacts_dir=BASELINE_BUILD_DIR,
                out_path=out_jsonl,
                use_deepseek=False,
                verify_hashes=False,
            )
            self.assertEqual(summary["input_count"], 3)
            self.assertEqual(summary["completed_count"], 1)
            self.assertEqual(summary["error_count"], 2)

            preds = contracts.read_rows(out_jsonl, missing_ok=False)
            traces = contracts.read_rows(Path(summary["trace_path"]), missing_ok=False)
            self.assertEqual(len(preds), 3)
            self.assertEqual(len(traces), 3)

            self.assertEqual(preds[0]["label"], "pass")
            self.assertEqual(preds[0]["applicability"], "not_applicable")
            self.assertEqual(preds[1]["execution_status"], "error")
            self.assertEqual(preds[1]["error_code"], "ERR_MEDIA_FILE_MISSING")
            self.assertEqual(preds[2]["execution_status"], "error")
            self.assertEqual(preds[2]["error_code"], "ERR_ARTIFACT_RULE_VERSION_NOT_FOUND")
            self.assertEqual(traces[2]["error_envelope"]["error_class"], "ArtifactBindingError")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
