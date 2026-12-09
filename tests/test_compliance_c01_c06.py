"""Regression tests for 5f9c913 compliance findings C01-C06."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from runtime.loader import load_and_verify_build_dir
from runtime.sop_executor import execute_rule_sop
from ui.build_scheduler import retry_failed_job_idempotent
from ui.evidence_service import get_evidence_detail, register_existing_infer_run
from ui.state_store import StateStore
from ui.version_plugin_service import (
    activate_candidate_version,
    register_build_dir_as_version,
    rollback_to_version,
    run_version_compare,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_DELIV = REPO_ROOT / "deliverables" / "baseline_build"


class TestComplianceC01ToC06(unittest.TestCase):
    def test_c02_reject_corrupted_artifact_on_register_activate_rollback(self) -> None:
        if not BASE_DELIV.is_dir():
            self.skipTest("deliverables/baseline_build not present")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            broken = td_p / "broken_build"
            shutil.copytree(BASE_DELIV, broken)
            # Corrupt a capability file to trigger ERR_ARTIFACT_CAP_HASH_MISMATCH
            cap_file = broken / "engine" / "capabilities" / "cross_source.py"
            cap_file.write_text(cap_file.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

            store = StateStore(td_p / "test.db")
            try:
                store.init_db_and_recover_interrupted()
                with self.assertRaises(ValueError):
                    register_build_dir_as_version(build_dir=broken, store=store, activate=True)

                # Even if manually inserted into DB, activate & rollback must reject it
                store.upsert_version(
                    version_id="rel-broken000001",
                    version_label="broken",
                    artifact_dir=str(broken),
                    artifact_sha256="0" * 64,
                    parent_artifact_sha256=None,
                    source_type="build",
                    activate=False,
                )
                with self.assertRaises(ValueError):
                    activate_candidate_version("rel-broken000001", store)
                with self.assertRaises(ValueError):
                    rollback_to_version("rel-broken000001", None, store)
            finally:
                store.close()

    def test_c02_unverified_historical_run_marks_provenance_unverified(self) -> None:
        if not BASE_DELIV.is_dir():
            self.skipTest("deliverables/baseline_build not present")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            pred_p = td_p / "orphan_preds.jsonl"
            in_p = td_p / "inputs.jsonl"
            in_p.write_text(
                json.dumps({"audit_unit_id": "u1", "rule_id": "R001", "rule_version": "3.0", "materials": []}) + "\n",
                encoding="utf-8",
            )
            pred_p.write_text(
                json.dumps(
                    {
                        "audit_unit_id": "u1",
                        "rule_id": "R001",
                        "rule_version": "3.0",
                        "execution_status": "completed",
                        "label": "pass",
                        "applicability": "applicable",
                        "reason_code": "ok",
                        "reason": "ok",
                        "artifact_version": "v1.0.0-mismatch",
                        "evidence": [],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            # Notice: NO orphan_preds.trace.jsonl!
            store = StateStore(td_p / "test.db")
            try:
                store.init_db_and_recover_interrupted()
                run = register_existing_infer_run(
                    run_id="orphan-run",
                    input_path=in_p,
                    predictions_path=pred_p,
                    artifact_dir=BASE_DELIV,
                    store=store,
                )
                self.assertEqual(run["artifact_sha256"], "unverified")
                detail = get_evidence_detail("orphan-run", "u1", store, td_p / "cache")
                self.assertEqual(detail.artifact_sha256, "unverified")
            finally:
                store.close()

    def test_c03_version_compare_rejects_mismatched_or_self_compared_predictions(self) -> None:
        if not BASE_DELIV.is_dir():
            self.skipTest("deliverables/baseline_build not present")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cand = td_p / "cand_copy"
            shutil.copytree(BASE_DELIV, cand)
            # Mutate a benign non-manifest trace file so cand has a different root_sha256
            (cand / "traces" / "_note.txt").write_text("cand", encoding="utf-8")

            pred_p = td_p / "preds.jsonl"
            in_p = td_p / "inputs.jsonl"
            ref_p = td_p / "refs.jsonl"
            in_p.write_text(
                json.dumps({"audit_unit_id": "u1", "rule_id": "R999", "rule_version": "3.0", "materials": []}) + "\n",
                encoding="utf-8",
            )
            pred_p.write_text(
                json.dumps(
                    {
                        "audit_unit_id": "u1",
                        "rule_id": "R999",
                        "rule_version": "3.0",
                        "execution_status": "completed",
                        "label": "pass",
                        "applicability": "applicable",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ref_p.write_text(
                json.dumps({"audit_unit_id": "u1", "rule_id": "R999", "rule_version": "3.0", "label": "pass", "applicability": "applicable"})
                + "\n",
                encoding="utf-8",
            )

            store = StateStore(td_p / "test.db")
            try:
                store.init_db_and_recover_interrupted()
                v_base = register_build_dir_as_version(build_dir=BASE_DELIV, store=store, activate=True)
                v_cand = register_build_dir_as_version(build_dir=cand, store=store, activate=False)
                # 1) Reject identical file for two different versions
                with self.assertRaises(ValueError) as cm:
                    run_version_compare(
                        base_version_id=v_base["version_id"],
                        candidate_version_id=v_cand["version_id"],
                        eval_input=in_p,
                        base_outputs=pred_p,
                        candidate_outputs=pred_p,
                        ref_path=ref_p,
                        store=store,
                        reports_dir=td_p / "reports",
                    )
                self.assertIn("拒绝自比", str(cm.exception))

                # 2) Reject predictions referencing rules not in the selected version
                pred_p2 = td_p / "preds2.jsonl"
                pred_p2.write_text(pred_p.read_text(encoding="utf-8"), encoding="utf-8")
                with self.assertRaises(ValueError) as cm2:
                    run_version_compare(
                        base_version_id=v_base["version_id"],
                        candidate_version_id=v_cand["version_id"],
                        eval_input=in_p,
                        base_outputs=pred_p,
                        candidate_outputs=pred_p2,
                        ref_path=ref_p,
                        store=store,
                        reports_dir=td_p / "reports",
                    )
                self.assertIn("不包含预测中的规则", str(cm2.exception))
            finally:
                store.close()

    def test_c04_undefined_threshold_clarification_three_branches(self) -> None:
        if not BASE_DELIV.is_dir():
            self.skipTest("deliverables/baseline_build not present")
        loaded = load_and_verify_build_dir(BASE_DELIV)
        resolve_cap = loaded["capability_resolver"]
        art = loaded["rules_by_key"][("R060", "3.0")]
        step_id = art["sop"]["checks"][0]["step_id"]

        base_ctx = {
            "rule_key": "R060@3.0",
            "compiled_rule": art,
            "artifact_sha256": "deadbeef",
            "review_date": "2026-06-01",
            "metadata": {"scenario": {"is_practice_box": True, "uses_tag": True}},
        }
        # Branch 1: outer package has model -> pass
        v1 = execute_rule_sop(
            base_ctx,
            {"bound_steps": {step_id: {"inputs": {"metadata": {"is_practice_box": True, "model_on_outer_package": True, "on_attached_tag": True}}}}, "clarification_facts": {}},
            resolve_cap,
        )
        self.assertEqual(v1["label"], "pass")

        # Branch 2: neither outer package nor tag has model -> reject
        v2 = execute_rule_sop(
            base_ctx,
            {"bound_steps": {step_id: {"inputs": {"metadata": {"is_practice_box": True, "model_on_outer_package": False, "on_attached_tag": False}}}}, "clarification_facts": {}},
            resolve_cap,
        )
        self.assertEqual(v2["label"], "reject")

        # Branch 3: outer missing, only tag has model -> ambiguous (clarification)
        v3 = execute_rule_sop(
            base_ctx,
            {"bound_steps": {step_id: {"inputs": {"metadata": {"is_practice_box": True, "model_on_outer_package": False, "on_attached_tag": True}}}}, "clarification_facts": {}},
            resolve_cap,
        )
        self.assertEqual(v3["label"], "ambiguous")
        self.assertEqual(v3["decided_phase"], "clarification")

    def test_c06_retry_build_rejects_infer_run_job(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = StateStore(td_p / "test.db")
            try:
                store.init_db_and_recover_interrupted()
                store.create_job(
                    job_id="job-infer-fail-1",
                    job_type="infer_run",
                    status="failed",
                    artifact_dir=str(td_p / "out"),
                    log_path=str(td_p / "infer.log"),
                    config={},
                )
                with self.assertRaises(ValueError) as cm:
                    retry_failed_job_idempotent("job-infer-fail-1", store, td_p / "builds")
                self.assertIn("infer_run", str(cm.exception))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
