"""Phase 2 plugin tests covering L-FUNC-01 ~ L-FUNC-12 & L-FUNC-16."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path
from typing import Any

from engine.official import contracts
from eval_plugins import conclusion_quality, evidence_grounding, version_compare
from tests.test_paths import (
    DEV_DIR,
    DEV_INPUTS_JSONL as DEV_INPUTS,
    DEV_REFS_JSONL as DEV_REFS,
    DEV_REF_PREDS_JSONL as DEV_REF_PREDS,
    has_data_pack,
)


def _make_pred_from_ref(ref: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    ev: list[dict[str, Any]] = []
    if contracts.visual_evidence_required(task, ref["applicability"]) and task.get("materials"):
        mat = task["materials"][0]
        ev.append(
            {
                "material_id": mat["material_id"],
                "page_index": mat["page_index"],
                "fact": f"规则 {ref['rule_id']} 验证核对记录",
            }
        )
    return {
        "audit_unit_id": ref["audit_unit_id"],
        "rule_id": ref["rule_id"],
        "rule_version": ref["rule_version"],
        "execution_status": "completed",
        "label": "pass" if ref["applicability"] == "not_applicable" else ref["label"],
        "applicability": ref["applicability"],
        "reason_code": "rule_not_applicable" if ref["applicability"] == "not_applicable" else "ok",
        "reason": "test prediction",
        "evidence": ev,
        "artifact_version": "v1.0.0-test",
        "trace_id": f"tr-{ref['audit_unit_id'][:8]}",
        "latency_ms": 1.0,
        "cost_units": None,
    }


@unittest.skipUnless(has_data_pack(), "Requires external data pack")
class TestEvaluatePhase2Plugins(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tasks = contracts.read_rows(DEV_INPUTS, missing_ok=False)
        cls.refs = contracts.read_rows(DEV_REFS, missing_ok=False)
        cls.ref_preds = contracts.read_rows(DEV_REF_PREDS, missing_ok=False)
        cls.tasks_by_id = {t["audit_unit_id"]: t for t in cls.tasks}
        cls.ctx = {"schema_version": "1.3.1", "purpose": "test", "input_dir": str(DEV_INPUTS.parent)}

    def test_l_func_01_to_09_conclusion_quality(self) -> None:
        # L-FUNC-01: Normal predictions on 64 public dev units
        r1 = conclusion_quality.evaluate(self.tasks, self.ref_preds, self.refs, self.ctx)
        self.assertEqual(r1["metrics"]["all"], 64)
        self.assertIsNotNone(r1["metrics"]["quality"])

        # L-FUNC-02: All 64 changed to ambiguous + applicable -> exact reference numbers
        all_ambig = []
        for task in self.tasks:
            ev = []
            if contracts.visual_evidence_required(task, "applicable") and task.get("materials"):
                m = task["materials"][0]
                ev.append({"material_id": m["material_id"], "page_index": m["page_index"], "fact": "待人工复核"})
            all_ambig.append(
                {
                    "audit_unit_id": task["audit_unit_id"],
                    "rule_id": task["rule_id"],
                    "rule_version": task["rule_version"],
                    "execution_status": "completed",
                    "label": "ambiguous",
                    "applicability": "applicable",
                    "reason_code": "uncertain",
                    "reason": "all ambiguous baseline",
                    "evidence": ev,
                    "artifact_version": "v1.0.0-test",
                    "trace_id": f"t-{task['audit_unit_id'][:8]}",
                    "latency_ms": 1.0,
                    "cost_units": None,
                }
            )
        r2 = conclusion_quality.evaluate(self.tasks, all_ambig, self.refs, self.ctx)
        m2 = r2["metrics"]
        self.assertEqual(m2["all"], 64)
        self.assertEqual(m2["correct"], 12)
        self.assertEqual(m2["invalid"], 0)
        self.assertAlmostEqual(m2["accuracy"], 0.1875, delta=1e-12)
        self.assertAlmostEqual(m2["machine_review_rate"], 0.0, delta=1e-12)
        self.assertIsNone(m2["machine_accuracy"])
        self.assertAlmostEqual(m2["correct_decisive_coverage"], 0.0, delta=1e-12)
        self.assertAlmostEqual(m2["quality"], 0.13125, delta=1e-12)

        # L-FUNC-03: All missing
        r3 = conclusion_quality.evaluate(self.tasks, [], self.refs, self.ctx)
        self.assertEqual(r3["metrics"]["all"], 64)
        self.assertEqual(r3["metrics"]["missing"], 64)
        self.assertEqual(r3["metrics"]["accuracy"], 0.0)
        self.assertEqual(r3["metrics"]["machine_review_rate"], 0.0)

        # L-FUNC-04: Duplicate output -> invalid
        preds_dup = copy.deepcopy(all_ambig) + [copy.deepcopy(all_ambig[0])]
        r4 = conclusion_quality.evaluate(self.tasks, preds_dup, self.refs, self.ctx)
        self.assertEqual(r4["metrics"]["invalid"], 1)

        # L-FUNC-05: Execution error stays in denominator `all`
        preds_err = copy.deepcopy(all_ambig)
        preds_err[0]["execution_status"] = "error"
        preds_err[0]["label"] = None
        preds_err[0]["error_code"] = "ERR_SIM"
        r5 = conclusion_quality.evaluate(self.tasks, preds_err, self.refs, self.ctx)
        self.assertEqual(r5["metrics"]["all"], 64)
        self.assertEqual(r5["metrics"]["error"], 1)

        # L-FUNC-06: Invalid label -> invalid, `all` unchanged
        preds_bad_lbl = copy.deepcopy(all_ambig)
        preds_bad_lbl[0]["label"] = "approve"
        r6 = conclusion_quality.evaluate(self.tasks, preds_bad_lbl, self.refs, self.ctx)
        self.assertEqual(r6["metrics"]["all"], 64)
        self.assertEqual(r6["metrics"]["invalid"], 1)

        # L-FUNC-07: Wrong rule_version -> invalid
        preds_bad_ver = copy.deepcopy(all_ambig)
        preds_bad_ver[0]["rule_version"] = "9.9"
        r7 = conclusion_quality.evaluate(self.tasks, preds_bad_ver, self.refs, self.ctx)
        self.assertEqual(r7["metrics"]["invalid"], 1)

        # L-FUNC-08: Extraneous unit -> counted separately, does not inflate `all`
        preds_ext = copy.deepcopy(all_ambig) + [
            {**all_ambig[0], "audit_unit_id": "u_extraneous_999"}
        ]
        r8 = conclusion_quality.evaluate(self.tasks, preds_ext, self.refs, self.ctx)
        self.assertEqual(r8["metrics"]["all"], 64)
        self.assertEqual(r8["metrics"]["extraneous"], 1)

        # L-FUNC-09: Empty reference set -> core metrics strictly None
        r9 = conclusion_quality.evaluate(self.tasks, all_ambig, [], self.ctx)
        self.assertEqual(r9["metrics"]["all"], 0)
        for k in ("accuracy", "machine_review_rate", "machine_accuracy", "applicability_accuracy", "correct_decisive_coverage", "quality"):
            self.assertIsNone(r9["metrics"][k])

    def test_l_func_10_to_12_evidence_grounding(self) -> None:
        # Pick a B001 task whose package/certificate PNG contains EDU-753
        b001_task = next(t for t in self.tasks if t["audit_unit_id"] == "ua9df5148546838d9e1ba5e1f51fd00de")
        b001_ref = next(r for r in self.refs if r["audit_unit_id"] == "ua9df5148546838d9e1ba5e1f51fd00de")
        pkg_mat = next(m for m in b001_task["materials"] if m["role"] == "package_photos")

        # L-FUNC-10: Valid citation AND real OCR fact match -> both separated and True
        good_pred = _make_pred_from_ref(b001_ref, b001_task)
        good_pred["evidence"] = [
            {
                "material_id": pkg_mat["material_id"],
                "page_index": pkg_mat["page_index"],
                "fact": "包装型号为 EDU-753，材料编号 QLAB-753826",
                "bbox": [0.10, 0.17, 0.45, 0.36],
            }
        ]
        res_good = evidence_grounding.evaluate([b001_task], [good_pred], [b001_ref], self.ctx)
        self.assertEqual(res_good["metrics"]["reference_valid_count"], 1)
        self.assertEqual(res_good["metrics"]["grounded_count"], 1)
        diag_good = res_good["diagnostics"][0]
        self.assertIn("reference_check", diag_good)
        self.assertIn("content_check", diag_good)
        self.assertTrue(diag_good["reference_check"]["reference_valid"])
        self.assertTrue(diag_good["content_check"]["grounded"])

        # L-FUNC-11: Missing material/page vs invalid bbox reported distinctly (no silent repair)
        bad_ref_pred = _make_pred_from_ref(b001_ref, b001_task)
        bad_ref_pred["evidence"] = [
            {"material_id": "m_nonexistent", "page_index": 1, "fact": "假材料"},
            {"material_id": pkg_mat["material_id"], "page_index": 1, "fact": "越界框", "bbox": [0.8, 0.2, 0.3, 1.5]},
        ]
        res_bad = evidence_grounding.evaluate([b001_task], [bad_ref_pred], [b001_ref], self.ctx)
        diag_bad = res_bad["diagnostics"][0]
        self.assertFalse(diag_bad["reference_check"]["reference_valid"])
        self.assertEqual(len(diag_bad["reference_check"]["missing_material_errors"]), 1)
        self.assertEqual(len(diag_bad["reference_check"]["invalid_bbox_errors"]), 1)
        self.assertFalse(diag_bad["content_check"]["grounded"])

        # L-FUNC-12: Real image file exists, valid bbox, BUT fact contradicts image content -> grounded MUST be False!
        fake_fact_pred = _make_pred_from_ref(b001_ref, b001_task)
        fake_fact_pred["evidence"] = [
            {
                "material_id": pkg_mat["material_id"],
                "page_index": pkg_mat["page_index"],
                "fact": "包装型号为 XYZ-999，并非申报型号",
                "bbox": [0.10, 0.17, 0.45, 0.36],
            }
        ]
        res_fake = evidence_grounding.evaluate([b001_task], [fake_fact_pred], [b001_ref], self.ctx)
        diag_fake = res_fake["diagnostics"][0]
        self.assertTrue(diag_fake["reference_check"]["reference_valid"])
        self.assertFalse(diag_fake["content_check"]["grounded"])
        self.assertEqual(diag_fake["content_check"]["content_verdict"], "unsupported_by_image_ocr")

    def test_l_func_16_version_compare_strict_bucketing(self) -> None:
        r30 = [r for r in self.refs if r["rule_id"] == "B001" and r["rule_version"] == "3.0"][:2]
        r31 = [r for r in self.refs if r["rule_id"] == "B001" and r["rule_version"] == "3.1"][:2]
        refs_mix = r30 + r31
        tasks_mix = [self.tasks_by_id[r["audit_unit_id"]] for r in refs_mix]

        # Baseline: r30[0] wrong, r30[1] right; r31[0] right, r31[1] wrong
        base_preds = []
        cand_preds = []
        for idx, r in enumerate(refs_mix):
            t = self.tasks_by_id[r["audit_unit_id"]]
            p_right = _make_pred_from_ref(r, t)
            p_wrong = copy.deepcopy(p_right)
            p_wrong["label"] = "ambiguous" if r["label"] != "ambiguous" else "pass"

            if idx in (0, 3):  # baseline wrong, candidate fixed
                base_preds.append(p_wrong)
                cand_preds.append(p_right)
            elif idx == 2:  # baseline right, candidate regressed
                base_preds.append(p_right)
                cand_preds.append(p_wrong)
            else:  # unchanged
                base_preds.append(p_right)
                cand_preds.append(p_right)

        res = version_compare.evaluate(
            tasks_mix,
            cand_preds,
            refs_mix,
            {"schema_version": "1.3.1", "purpose": "compare", "baseline_outputs": base_preds},
        )
        self.assertEqual(res["metrics"]["bucket_count"], 2)
        self.assertEqual(res["metrics"]["fixed_count"], 2)
        self.assertEqual(res["metrics"]["regressed_count"], 1)
        self.assertEqual(res["metrics"]["unchanged_count"], 1)

        by_bucket = {d["rule_key"]: d for d in res["diagnostics"]}
        self.assertEqual(by_bucket["B001@3.0"]["fixed_ids"], [r30[0]["audit_unit_id"]])
        self.assertEqual(by_bucket["B001@3.0"]["regressed_ids"], [])
        self.assertEqual(by_bucket["B001@3.0"]["unchanged_ids"], [r30[1]["audit_unit_id"]])
        self.assertEqual(by_bucket["B001@3.1"]["fixed_ids"], [r31[1]["audit_unit_id"]])
        self.assertEqual(by_bucket["B001@3.1"]["regressed_ids"], [r31[0]["audit_unit_id"]])
        self.assertEqual(by_bucket["B001@3.1"]["unchanged_ids"], [])


if __name__ == "__main__":
    unittest.main()
