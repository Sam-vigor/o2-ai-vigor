"""Wave 1 Verification: SQLite StateStore, Rule Import Isolation & Real Build Scheduler.

Covers: P-TASK-01, P-TASK-02, P-TASK-03, P-TASK-04, P-TASK-05, P-TASK-06, P-TASK-10, P-UX-03 (Scenes 1 & 2).
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from builder.dag_manager import build_dependency_graph
from builder.packager import seal_build_directory
from engine.capabilities import export_capability_catalog
from engine.official.artifact_hash import path_digest
from ui.build_scheduler import (
    query_job_items,
    retry_failed_job_idempotent,
    start_batch_build,
    start_single_rule_build,
    wait_for_job_completion,
)
from ui.rule_import_service import import_rules_from_source, list_rules
from ui.state_store import StateStore
from tests.test_paths import (
    BASELINE_BUILD_DIR as BASELINE_BUILD,
    REPO_ROOT,
    RULES_60_PATH as RULES_60_JSONL,
    RULES_PACK_DIR,
    has_baseline_build,
    has_data_pack,
)


def _prepare_synced_prev_build(dst: Path) -> Path:
    """Copy baseline compiled rules & seal with current capabilities so reuse triggers cleanly."""
    shutil.copytree(BASELINE_BUILD, dst)
    caps = export_capability_catalog(REPO_ROOT / "engine" / "capabilities")
    compiled_arts = []
    compiled_recs = []
    for rf in sorted((dst / "engine" / "rules").glob("*.json")):
        art = json.loads(rf.read_text(encoding="utf-8"))
        compiled_arts.append(art)
        compiled_recs.append(
            {
                "rule_id": art["rule_id"],
                "rule_version": art["rule_version"],
                "artifact_version": art["artifact"]["version"],
                "artifact_sha256": path_digest(rf),
                "status": "built",
            }
        )
    dag = build_dependency_graph(compiled_arts, caps, dst / "engine" / "rules")
    (dst / "build_dag.json").write_text(json.dumps(dag, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    rt_cfg = json.loads((dst / "engine" / "runtime_config.json").read_text(encoding="utf-8"))
    seal_build_directory(dst, compiled_recs, REPO_ROOT / "engine" / "capabilities", rt_cfg)
    return dst


@unittest.skipUnless(has_data_pack() and has_baseline_build(), "Requires external data pack and sealed baseline build")
class TestUIWave1StoreImportBuild(unittest.TestCase):
    def test_p_task_01_02_03_import_idempotent_and_bad_row_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "o2_console.db")
            try:
                store.init_db_and_recover_interrupted()

                # P-TASK-01: Import full pack (60 advanced + 2 base versions = 62 unique)
                res1 = import_rules_from_source(RULES_PACK_DIR, RULES_PACK_DIR.name, store)
                self.assertEqual(res1.error_count, 0)
                self.assertEqual(res1.advanced_unique_count, 60)
                self.assertEqual(res1.base_unique_count, 2)
                self.assertEqual(res1.unique_active_count, 62)

                # P-TASK-02: Re-import exact same rules -> idempotent, still 60 / 62 unique
                res2 = import_rules_from_source(RULES_60_JSONL, RULES_60_JSONL.name, store)
                self.assertEqual(res2.error_count, 0)
                self.assertEqual(res2.advanced_unique_count, 60)
                self.assertEqual(res2.unique_active_count, 62)

                # P-TASK-03 & P-UX-03 Scene 1: Inject 2 malformed lines alongside valid rules
                raw_lines = RULES_60_JSONL.read_text(encoding="utf-8").splitlines()
                corrupted_lines = list(raw_lines)
                corrupted_lines.insert(4, "{broken_json_not_valid:::")  # line 5
                corrupted_lines.insert(17, json.dumps({"rule_id": "R999", "version": "1.0"}))  # missing rule_text at line 18
                bad_file = Path(td) / "mixed_bad_rules.jsonl"
                bad_file.write_text("\n".join(corrupted_lines) + "\n", encoding="utf-8")

                res3 = import_rules_from_source(bad_file, bad_file.name, store)
                self.assertEqual(res3.error_count, 2)
                self.assertEqual([e.line_no for e in res3.errors], [5, 18])
                self.assertIsNotNone(res3.error_card)
                assert res3.error_card is not None
                self.assertEqual(res3.error_card.scene, "rule_import_error")
                self.assertTrue(len(res3.error_card.next_actions) >= 2)
                self.assertIn("5", res3.error_card.failed_target)
                # Valid 60 advanced rules remain accessible
                listed = list_rules(store, group="advanced")
                self.assertEqual(listed["advanced_distinct_ids"], 60)
                self.assertEqual(len(listed["rules"]), 60)
            finally:
                store.close()

    def test_p_task_04_single_real_build(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = StateStore(td_p / "o2_console.db")
            try:
                store.init_db_and_recover_interrupted()
                import_rules_from_source(RULES_60_JSONL, RULES_60_JSONL.name, store)

                synced_prev = _prepare_synced_prev_build(td_p / "prev_synced")
                job = start_single_rule_build(
                    rule_id="R001",
                    rule_version="3.0",
                    out_root=td_p / "builds",
                    store=store,
                    prev_build_dir=synced_prev,
                    wait=True,
                )
                self.assertIsNotNone(job["pid"])
                self.assertGreater(int(job["pid"]), 0)
                self.assertEqual(job["status"], "completed")
                self.assertEqual(job["completed_count"], 1)
                self.assertEqual(job["failed_count"], 0)
                self.assertTrue((Path(job["artifact_dir"]) / "artifact_manifest.json").is_file())
                self.assertTrue((Path(job["artifact_dir"]) / "engine" / "rules" / "R001@3.0.json").is_file())
                self.assertIsNotNone(job["artifact_sha256"])
            finally:
                store.close()

    def test_p_task_05_06_10_batch_build_failure_filter_and_idempotent_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = StateStore(td_p / "o2_console.db")
            try:
                store.init_db_and_recover_interrupted()
                import_rules_from_source(RULES_60_JSONL, RULES_60_JSONL.name, store)

                synced_prev = _prepare_synced_prev_build(td_p / "prev_synced")
                # Build all 60 advanced rules -> status counts strictly sum to 60
                batch_job = start_batch_build(
                    rule_uids=None,
                    out_root=td_p / "builds",
                    store=store,
                    prev_build_dir=synced_prev,
                    wait=True,
                )
                self.assertEqual(batch_job["status"], "completed")
                summary = query_job_items(store, batch_job["job_id"])
                self.assertEqual(summary["total_count"], 60)
                self.assertEqual(sum(summary["status_counts"].values()), 60)
                self.assertEqual(summary["status_counts"]["failed"], 0)

                # Now inject 2 deliberately failing rules into a 5-rule batch to test P-TASK-06 & P-TASK-10
                bad_rules = [
                    {
                        "rule_id": "R001",
                        "version": "3.0",
                        "title": "R001",
                        "rule_text": json.loads(RULES_60_JSONL.read_text(encoding="utf-8").splitlines()[0])["rule_text"],
                    },
                    {
                        "rule_id": "R901",
                        "version": "1.0",
                        "title": "故意失败规则1",
                        "rule_text": "bad",
                        "force_build_fail": True,
                        "force_error_code": "BUILD_COMPILE_ERROR",
                        "force_error_reason": "测试编译失败原因1",
                    },
                    {
                        "rule_id": "R902",
                        "version": "1.0",
                        "title": "故意失败规则2",
                        "rule_text": "bad",
                        "force_build_fail": True,
                        "force_error_code": "BUILD_SYNTAX_ERROR",
                        "force_error_reason": "测试编译失败原因2",
                    },
                ]
                bad_pack = td_p / "mixed_batch.jsonl"
                bad_pack.write_text(
                    "\n".join(json.dumps(x, ensure_ascii=False) for x in bad_rules) + "\n",
                    encoding="utf-8",
                )
                import_rules_from_source(bad_pack, bad_pack.name, store)

                mixed_job = start_batch_build(
                    rule_uids=["R001@3.0", "R901@1.0", "R902@1.0"],
                    out_root=td_p / "builds",
                    store=store,
                    prev_build_dir=synced_prev,
                    wait=True,
                )
                self.assertEqual(mixed_job["status"], "partial_failed")
                all_sum = query_job_items(store, mixed_job["job_id"])
                self.assertEqual(all_sum["total_count"], 3)
                self.assertIsNotNone(all_sum["error_card"])
                self.assertEqual(all_sum["error_card"]["scene"], "build_failure")

                # P-TASK-06: Failed filtering & error_code filtering
                fail_only = query_job_items(store, mixed_job["job_id"], status_filter="failed")
                self.assertEqual(len(fail_only["items"]), 2)
                code_filtered = query_job_items(
                    store, mixed_job["job_id"], status_filter="failed", error_code_filter="BUILD_SYNTAX_ERROR"
                )
                self.assertEqual(len(code_filtered["items"]), 1)
                self.assertEqual(code_filtered["items"][0]["rule_id"], "R902")

                # P-TASK-10: Idempotent retry (two sequential retry triggers while child active -> 1 child)
                r1 = retry_failed_job_idempotent(
                    mixed_job["job_id"],
                    store,
                    td_p / "builds",
                    prev_build_dir=synced_prev,
                    step_delay_ms=250,
                    wait=False,
                )
                r2 = retry_failed_job_idempotent(
                    mixed_job["job_id"],
                    store,
                    td_p / "builds",
                    prev_build_dir=synced_prev,
                    wait=False,
                )
                self.assertTrue(r1["created_new"])
                self.assertFalse(r2["created_new"])
                self.assertEqual(r1["retry_job"]["job_id"], r2["retry_job"]["job_id"])
                # Wait for child to settle before tempdir cleanup
                wait_for_job_completion(store, r1["retry_job"]["job_id"], timeout_sec=30.0)
                # Original failed job remains preserved
                orig = store.get_job(mixed_job["job_id"])
                self.assertIsNotNone(orig)
                assert orig is not None
                self.assertEqual(orig["status"], "partial_failed")
                self.assertEqual(orig["failed_count"], 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
