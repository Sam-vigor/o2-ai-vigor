"""Wave 2 Verification: Evidence Visualization, Consistent Export, Version Compare/Activate/Rollback & Isolated Plugins.

Covers: P-TASK-07, P-TASK-08, P-TASK-09, P-TASK-12, P-TASK-13, P-TASK-14, P-TASK-15, P-UX-02, P-UX-03 Scene 3.
"""

from __future__ import annotations

import csv
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from builder.packager import seal_build_directory
from engine.official import contracts
from engine.official.artifact_hash import path_digest
from eval_plugins import version_compare as vc_plugin
from ui.evidence_service import (
    export_results,
    get_evidence_detail,
    list_run_units,
    register_existing_infer_run,
    resolve_safe_image_path,
    run_infer_with_active_version,
)
from ui.rule_import_service import import_rules_from_source
from ui.state_store import StateStore
from ui.version_plugin_service import (
    activate_candidate_version,
    register_build_dir_as_version,
    rollback_to_version,
    run_isolated_evaluation,
    run_version_compare,
    toggle_plugin_enabled,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_PACK = Path(r"e:\Desktop\SHIEYIN比赛\产品审核官\赛题数据\O2_AI商品审核官_资料包")
RULES_60 = DATA_PACK / "01_规则包" / "进阶规则60条.jsonl"
DEV_INPUTS = DATA_PACK / "03_公开开发集" / "inputs" / "audit_inputs.jsonl"
DEV_REFS = DATA_PACK / "03_公开开发集" / "references" / "audit_gold.jsonl"
BASELINE_BUILD = REPO_ROOT / "runs" / "baseline_build"
BASE_PREDS_V5 = REPO_ROOT / "runs" / "dev_infer_predictions_v5.jsonl"
CAND_PREDS_V6 = REPO_ROOT / "runs" / "dev_infer_predictions_v6.jsonl"


def _make_mini_build_dir(dst_dir: Path, artifact_ver_tag: str) -> Path:
    """Create a real sealed 1-rule BUILD_DIR copy with a distinct artifact_version."""
    shutil.copytree(BASELINE_BUILD, dst_dir)
    r60_file = dst_dir / "engine" / "rules" / "R060@3.0.json"
    obj = json.loads(r60_file.read_text(encoding="utf-8"))
    obj["artifact"]["version"] = artifact_ver_tag
    r60_file.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    compiled_records = []
    manifest = json.loads((dst_dir / "artifact_manifest.json").read_text(encoding="utf-8"))
    for ent in manifest["entries"]:
        rf = dst_dir / ent["path"]
        rec_sha = path_digest(rf)
        art_ver = artifact_ver_tag if ent["rule_id"] == "R060" else ent["artifact_version"]
        compiled_records.append(
            {
                "rule_id": ent["rule_id"],
                "rule_version": ent["rule_version"],
                "artifact_version": art_ver,
                "artifact_sha256": rec_sha,
                "status": "built",
            }
        )
    runtime_cfg = json.loads((dst_dir / "engine" / "runtime_config.json").read_text(encoding="utf-8"))
    seal_build_directory(
        build_dir=dst_dir,
        compiled_records=compiled_records,
        capabilities_dir=REPO_ROOT / "engine" / "capabilities",
        runtime_config=runtime_cfg,
    )
    return dst_dir


class TestUIWave2EvidenceVersionPlugin(unittest.TestCase):
    def test_p_task_07_08_12_evidence_explain_and_consistent_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = StateStore(td_p / "o2_console.db")
            try:
                store.init_db_and_recover_interrupted()
                import_rules_from_source(RULES_60, RULES_60.name, store)
                register_build_dir_as_version(
                    build_dir=BASELINE_BUILD, store=store, version_label="baseline", activate=True
                )
                register_existing_infer_run(
                    run_id="dev-v6",
                    input_path=DEV_INPUTS,
                    predictions_path=CAND_PREDS_V6,
                    artifact_dir=BASELINE_BUILD,
                    store=store,
                )

                units_info = list_run_units("dev-v6", store)
                self.assertEqual(units_info["total_count"], 64)

                # Pick a unit with non-empty visual evidence (B001@3.1 reject)
                detail = get_evidence_detail(
                    "dev-v6", "uc6adebe94d8dd1bbe360263760a4bdd0", store, td_p / "media_cache"
                )
                # P-UX-02 all 5 mandatory fields
                self.assertEqual(detail.rule_id, "B001")
                self.assertEqual(detail.rule_version, "3.1")
                self.assertTrue(len(detail.rule_spec_excerpt) > 10)
                self.assertTrue(len(detail.rule_full_text) > 20)
                self.assertEqual(detail.label, "reject")
                self.assertEqual(detail.applicability, "applicable")
                self.assertTrue(len(detail.reason_text) > 5)
                self.assertGreaterEqual(len(detail.evidences), 1)
                self.assertIsNotNone(detail.evidences[0].bbox_xyxy)
                self.assertEqual(detail.evidences[0].source_page, 1)
                self.assertEqual(detail.evidences[0].image_width, 1440)
                self.assertEqual(detail.evidences[0].image_height, 1080)
                self.assertEqual(len(detail.artifact_sha256), 64)

                img_path = resolve_safe_image_path(
                    detail.evidences[0].material_id, 1, "dev-v6", store, td_p / "media_cache"
                )
                self.assertTrue(img_path.is_file())
                with self.assertRaises(KeyError):
                    resolve_safe_image_path("../etc/passwd", 1, "dev-v6", store, td_p / "media_cache")

                # P-TASK-12: CSV & JSONL export match backend 100%
                csv_path, csv_meta = export_results("dev-v6", "csv", store, td_p / "exports")
                jsonl_path, jsonl_meta = export_results("dev-v6", "jsonl", store, td_p / "exports")
                self.assertEqual(csv_meta["row_count"], 64)
                self.assertEqual(jsonl_meta["row_count"], 64)
                with csv_path.open("r", encoding="utf-8") as f:
                    csv_rows = list(csv.DictReader(f))
                self.assertEqual(len(csv_rows), 64)
                self.assertEqual([r["audit_unit_id"] for r in csv_rows], csv_meta["audit_unit_ids"])
                jsonl_rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(jsonl_rows), 64)
                self.assertEqual(jsonl_rows[0]["artifact_sha256"], path_digest(BASELINE_BUILD))
            finally:
                store.close()

    def test_p_task_09_13_14_version_compare_activate_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = StateStore(td_p / "o2_console.db")
            reg_path = td_p / "version_registry.json"
            try:
                store.init_db_and_recover_interrupted()
                base_ver = register_build_dir_as_version(
                    build_dir=BASELINE_BUILD,
                    store=store,
                    version_label="baseline_v6",
                    source_type="build",
                    activate=True,
                    registry_path=reg_path,
                )
                cand_dir = _make_mini_build_dir(td_p / "cand_build", "v2.0.0-candidate99")
                cand_ver = register_build_dir_as_version(
                    build_dir=cand_dir,
                    store=store,
                    version_label="candidate_iter",
                    source_type="iterate",
                    activate=False,
                    parent_sha256=base_ver["artifact_sha256"],
                    registry_path=reg_path,
                )
                self.assertNotEqual(base_ver["artifact_sha256"], cand_ver["artifact_sha256"])

                # P-TASK-09: Version compare matches direct official version_compare plugin
                cmp_res = run_version_compare(
                    base_version_id=base_ver["version_id"],
                    candidate_version_id=cand_ver["version_id"],
                    eval_input=DEV_INPUTS,
                    base_outputs=BASE_PREDS_V5,
                    candidate_outputs=CAND_PREDS_V6,
                    ref_path=DEV_REFS,
                    store=store,
                    reports_dir=td_p / "reports",
                )
                direct = vc_plugin.evaluate(
                    inputs=contracts.read_rows(DEV_INPUTS),
                    outputs=contracts.read_rows(CAND_PREDS_V6),
                    references=contracts.read_rows(DEV_REFS),
                    context={"baseline_outputs": contracts.read_rows(BASE_PREDS_V5)},
                )
                self.assertEqual(cmp_res.fixed_count, direct["metrics"]["fixed_count"])
                self.assertEqual(cmp_res.new_error_count, direct["metrics"]["regressed_count"])
                self.assertEqual(cmp_res.unchanged_count, direct["metrics"]["unchanged_count"])

                # Prepare a 1-task input JSONL with its local material asset copied cleanly into td_p
                all_tasks = contracts.read_rows(DEV_INPUTS)
                task0 = json.loads(json.dumps(all_tasks[0]))
                for m in task0.get("materials") or []:
                    rel = m["relative_path"]
                    src_asset = DEV_INPUTS.parent / rel
                    dst_asset = td_p / rel
                    dst_asset.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_asset, dst_asset)
                one_task_file = td_p / "one_r060.jsonl"
                one_task_file.write_text(json.dumps(task0, ensure_ascii=False) + "\n", encoding="utf-8")

                # P-TASK-13: Activate candidate -> new infer binds candidate SHA256
                activate_candidate_version(cand_ver["version_id"], store, registry_path=reg_path)
                infer_cand = run_infer_with_active_version(
                    one_task_file, td_p / "infer_out_1", store, no_vlm=True, max_workers=1
                )
                self.assertEqual(infer_cand["artifact_sha256"], cand_ver["artifact_sha256"])
                cand_pred_rows = contracts.read_rows(Path(infer_cand["run"]["predictions_path"]))
                self.assertEqual(cand_pred_rows[0]["artifact_version"], "v2.0.0-candidate99")

                # P-TASK-14: Rollback to baseline -> active pointer & subsequent infer bind exact baseline SHA256
                rollback_to_version(
                    base_ver["version_id"],
                    expected_sha256=base_ver["artifact_sha256"],
                    store=store,
                    registry_path=reg_path,
                )
                active_now = store.get_active_version()
                self.assertIsNotNone(active_now)
                assert active_now is not None
                self.assertEqual(active_now["artifact_sha256"], base_ver["artifact_sha256"])

                infer_rb = run_infer_with_active_version(
                    one_task_file, td_p / "infer_out_2", store, no_vlm=True, max_workers=1
                )
                self.assertEqual(infer_rb["artifact_sha256"], base_ver["artifact_sha256"])
            finally:
                store.close()

    def test_p_task_15_and_ux_03_plugin_disable_and_fault_card(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = StateStore(td_p / "o2_console.db")
            try:
                store.init_db_and_recover_interrupted()
                store.sync_plugins_from_manifest(REPO_ROOT / "eval_framework" / "plugins_manifest.json")
                runtime_manifest = td_p / "runtime_manifest.json"

                # Disable slow/extra plugins except conclusion_quality; disable evidence_grounding
                toggle_plugin_enabled("evidence_grounding", False, store, runtime_manifest)
                toggle_plugin_enabled("version_compare", False, store, runtime_manifest)

                eval_res = run_isolated_evaluation(
                    eval_input=DEV_INPUTS,
                    outputs_path=CAND_PREDS_V6,
                    ref_path=DEV_REFS,
                    store=store,
                    reports_dir=td_p / "eval_reports",
                    runtime_manifest_path=runtime_manifest,
                )
                # P-TASK-15: disabled plugin has call_count == 0, conclusion_quality ran normally
                self.assertEqual(eval_res.call_counts.get("evidence_grounding"), 0)
                self.assertIn("evidence_grounding", eval_res.skipped_disabled_plugins)
                self.assertEqual(eval_res.call_counts.get("conclusion_quality"), 1)
                self.assertIn("accuracy", eval_res.reports_by_plugin["conclusion_quality"]["metrics"])

                # P-UX-03 Scene 3: Faulting plugin generates ActionableErrorCard while healthy plugin succeeds
                store.register_plugin(
                    plugin_id="broken_mock_plugin",
                    version="1.0.0",
                    schema_version="1.3.1",
                    enabled=True,
                    entry_path="nonexistent_module_for_test:evaluate",
                    timeout_sec=10.0,
                    description="Fault test plugin",
                )
                fault_res = run_isolated_evaluation(
                    eval_input=DEV_INPUTS,
                    outputs_path=CAND_PREDS_V6,
                    ref_path=DEV_REFS,
                    store=store,
                    reports_dir=td_p / "eval_reports_2",
                    runtime_manifest_path=runtime_manifest,
                )
                self.assertTrue(len(fault_res.error_cards) >= 1)
                card = fault_res.error_cards[0]
                self.assertEqual(card.scene, "plugin_failure")
                self.assertIn("broken_mock_plugin", card.failed_target)
                self.assertTrue(len(card.next_actions) >= 2)
                # Healthy plugin still outputs full report
                self.assertIn("accuracy", fault_res.reports_by_plugin["conclusion_quality"]["metrics"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
