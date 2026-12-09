"""Wave 4 Stress Tests: Kill-Mid-Run Crash Recovery (P-TASK-11) & Full Server Restart ID Persistence (P-TASK-16)."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import psutil
from fastapi.testclient import TestClient

from builder.dag_manager import build_dependency_graph
from builder.packager import seal_build_directory
from engine.capabilities import export_capability_catalog
from engine.official.artifact_hash import path_digest
from ui.api_server import create_app
from ui.build_scheduler import resume_interrupted_job, start_batch_build
from ui.rule_import_service import import_rules_from_source
from ui.state_store import StateStore
from ui.version_plugin_service import register_build_dir_as_version, toggle_plugin_enabled
from tests.test_paths import (
    BASELINE_BUILD_DIR as BASELINE_BUILD,
    REPO_ROOT,
    RULES_60_PATH as RULES_60,
    has_baseline_build,
    has_data_pack,
)


def _prepare_synced_prev_build(dst: Path) -> Path:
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
class TestUIWave4CrashAndRestart(unittest.TestCase):
    def test_p_task_11_kill_and_resume_preserves_completed_items(self) -> None:
        """Start batch build -> wait >=3 built -> kill worker pid -> recover -> resume -> 0 lost."""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            db_path = td_p / "o2_console.db"
            store = StateStore(db_path)
            try:
                store.init_db_and_recover_interrupted()
                imp = import_rules_from_source(RULES_60, RULES_60.name, store)
                self.assertEqual(imp.advanced_unique_count, 60)

                synced_prev = _prepare_synced_prev_build(td_p / "prev_synced")
                target_uids = [f"R{i:03d}@3.0" for i in range(1, 13)]  # 12 rules
                job = start_batch_build(
                    rule_uids=target_uids,
                    out_root=td_p / "builds",
                    store=store,
                    prev_build_dir=synced_prev,
                    step_delay_ms=150,
                    wait=False,
                )
                jid = job["job_id"]
                pid = int(job["pid"])

                # Wait until at least 3 items complete
                deadline = time.monotonic() + 30.0
                progressed = 0
                while time.monotonic() < deadline:
                    cur = store.get_job(jid)
                    assert cur is not None
                    progressed = int(cur["completed_count"])
                    if progressed >= 3:
                        break
                    time.sleep(0.15)
                self.assertGreaterEqual(progressed, 3, "Worker did not complete >=3 items before kill")

                # Forcibly kill OS worker subprocess (simulate power-off / SIGKILL)
                proc = psutil.Process(pid)
                for child in proc.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
                proc.kill()
                proc.wait(timeout=10)
            finally:
                store.close()

            # Simulate brand-new server process startup & recovery scan
            store2 = StateStore(db_path)
            try:
                recovery = store2.init_db_and_recover_interrupted()
                self.assertIn(jid, recovery["recovered_job_ids"])

                rec_job = store2.get_job(jid)
                assert rec_job is not None
                self.assertEqual(rec_job["status"], "interrupted_recoverable")

                items_before_resume = store2.get_job_items(jid)
                already_done_uids = {
                    f"{it['rule_id']}@{it['rule_version']}": it["status"]
                    for it in items_before_resume
                    if it["status"] in ("built", "skipped_reused")
                }
                self.assertGreaterEqual(len(already_done_uids), 3)

                # Resume remaining pending items
                resumed_job = resume_interrupted_job(jid, store2, step_delay_ms=0, wait=True)
                self.assertEqual(resumed_job["status"], "completed")
                self.assertEqual(resumed_job["completed_count"], 12)
                self.assertEqual(resumed_job["failed_count"], 0)
            finally:
                store2.close()

    def test_p_task_16_full_restart_persistence_all_four_object_classes_identical_ids(self) -> None:
        """Restart FastAPI app on same state_dir -> all 4 object classes restore with 100% identical IDs."""
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)

            synced_prev = _prepare_synced_prev_build(state_dir / "prev_synced")
            # Boot #1: populate all 4 core object classes
            app1 = create_app(state_dir=state_dir, seed_defaults=True)
            with TestClient(app1) as c1:
                c1.post(
                    "/api/rules/import",
                    files={"file": (RULES_60.name, RULES_60.read_bytes(), "application/jsonl")},
                )
                r_bld = c1.post(
                    "/api/builds/single",
                    json={"rule_id": "R001", "rule_version": "3.0", "prev_build_dir": str(synced_prev), "wait": True},
                )
                self.assertEqual(r_bld.status_code, 200)

                # Toggle one plugin off & verify report persists
                c1.post("/api/plugins/evidence_grounding/toggle", json={"enabled": False})
                store1: StateStore = app1.state.store
                store1.save_eval_report(
                    report_id="rep-restart-check-001",
                    report_type="eval_single",
                    base_version_id=c1.get("/api/bootstrap").json()["active_version"]["version_id"],
                    candidate_version_id=None,
                    summary_json={"ok": True, "score": 0.99},
                    report_path=str(state_dir / "dummy_rep.json"),
                )

                boot1 = c1.get("/api/bootstrap").json()
                rules1 = [r["rule_uid"] for r in c1.get("/api/rules").json()["rules"]]
                jobs1 = [j["job_id"] for j in boot1["jobs"]]
                vers1 = [v["version_id"] for v in boot1["versions"]]
                active1 = boot1["active_version"]["version_id"]
                plugins1 = {p["plugin_id"]: p["enabled"] for p in boot1["plugins"]}
                reports1 = [rep["report_id"] for rep in boot1["eval_reports"]]

            # Boot #2: completely fresh FastAPI instance pointing at same state_dir
            app2 = create_app(state_dir=state_dir, seed_defaults=True)
            with TestClient(app2) as c2:
                boot2 = c2.get("/api/bootstrap").json()
                rules2 = [r["rule_uid"] for r in c2.get("/api/rules").json()["rules"]]
                jobs2 = [j["job_id"] for j in boot2["jobs"]]
                vers2 = [v["version_id"] for v in boot2["versions"]]
                active2 = boot2["active_version"]["version_id"]
                plugins2 = {p["plugin_id"]: p["enabled"] for p in boot2["plugins"]}
                reports2 = [rep["report_id"] for rep in boot2["eval_reports"]]

                self.assertEqual(rules1, rules2)
                self.assertEqual(len(rules2), 60)
                self.assertEqual(jobs1, jobs2)
                self.assertEqual(vers1, vers2)
                self.assertEqual(active1, active2)
                self.assertEqual(plugins1, plugins2)
                self.assertFalse(plugins2["evidence_grounding"])
                self.assertEqual(reports1, reports2)
                self.assertIn("rep-restart-check-001", reports2)


if __name__ == "__main__":
    unittest.main()
