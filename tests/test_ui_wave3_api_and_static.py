"""Wave 3 Verification: FastAPI REST Routes, Offline Static UI Assets & app.py Unified CLI.

Covers: P-UX-01, P-UX-02, P-UX-03, P-UX-04, offline assets check, app.py subcommands.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from builder.dag_manager import build_dependency_graph
from builder.packager import seal_build_directory
from engine.capabilities import export_capability_catalog
from engine.official.artifact_hash import path_digest
from ui.api_server import create_app
from tests.test_paths import (
    BASELINE_BUILD_DIR as BASELINE_BUILD,
    REPO_ROOT,
    RULES_60_PATH as RULES_60,
    has_baseline_build,
    has_data_pack,
    has_dev_preds_pair,
)

STATIC_DIR = REPO_ROOT / "ui" / "static"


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


class TestUIWave3APIAndStatic(unittest.TestCase):
    def test_static_assets_are_offline_and_cover_ux_requirements(self) -> None:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
        js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

        # Zero external CDN dependencies
        for name, content in (("index.html", html), ("styles.css", css), ("app.js", js)):
            self.assertNotIn("https://", content, f"{name} must not link external https CDN")
            self.assertNotIn("http://", content, f"{name} must not link external http CDN")

        # P-UX-01: 5 top entrypoints visible in HTML
        for label in ("导入全部规则", "单条真实构建", "证据定位", "候选激活", "版本回滚"):
            self.assertIn(label, html)

        # P-UX-04: 5 key views
        for view in ("规则管理", "构建状态", "审核证据", "版本比较", "插件配置"):
            self.assertIn(view, html)

    @unittest.skipUnless(
        has_data_pack() and has_baseline_build() and has_dev_preds_pair(),
        "Requires external data pack, baseline build, and dev prediction pair",
    )
    def test_fastapi_endpoints_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(state_dir=Path(td), seed_defaults=True)
            with TestClient(app) as client:
                r_idx = client.get("/")
                self.assertEqual(r_idx.status_code, 200)
                self.assertIn("O2 AI 商品审核官", r_idx.text)

                r_boot = client.get("/api/bootstrap")
                self.assertEqual(r_boot.status_code, 200)
                boot = r_boot.json()
                self.assertIsNotNone(boot["active_version"])
                self.assertGreaterEqual(boot["counts"]["plugins_count"], 3)

                # Upload rules via multipart POST /api/rules/import
                r_imp = client.post(
                    "/api/rules/import",
                    files={"file": (RULES_60.name, RULES_60.read_bytes(), "application/jsonl")},
                )
                self.assertEqual(r_imp.status_code, 200)
                imp_data = r_imp.json()
                self.assertEqual(imp_data["advanced_unique_count"], 60)

                # Query rule original text (P-TASK-08)
                r_txt = client.get("/api/rules/R001/3.0/text")
                self.assertEqual(r_txt.status_code, 200)
                self.assertEqual(r_txt.json()["rule_id"], "R001")

                synced_prev = _prepare_synced_prev_build(Path(td) / "prev_synced")
                # Single build via API with wait=true (P-TASK-04)
                r_bld = client.post(
                    "/api/builds/single",
                    json={"rule_id": "R001", "rule_version": "3.0", "prev_build_dir": str(synced_prev), "wait": True},
                )
                self.assertEqual(r_bld.status_code, 200)
                job = r_bld.json()["job"]
                self.assertEqual(job["status"], "completed")
                self.assertGreater(job["pid"], 0)

                # Evidence & Media & Export on seeded baseline run
                r_runs = client.get("/api/infer/runs")
                self.assertEqual(r_runs.status_code, 200)
                runs_list = r_runs.json().get("runs") or []
                self.assertGreaterEqual(len(runs_list), 1)
                seeded_run_id = runs_list[0]["run_id"]
                r_units = client.get(f"/api/infer/runs/{seeded_run_id}/units")
                self.assertEqual(r_units.status_code, 200)
                units = r_units.json()["units"]
                self.assertEqual(len(units), 64)

                uid = "uc6adebe94d8dd1bbe360263760a4bdd0"
                r_ev = client.get(f"/api/evidence/{seeded_run_id}/{uid}")
                self.assertEqual(r_ev.status_code, 200)
                ev = r_ev.json()
                self.assertEqual(ev["rule_id"], "B001")
                self.assertTrue(ev["evidences"][0]["image_url"].startswith("/api/media/"))

                r_media = client.get(ev["evidences"][0]["image_url"])
                self.assertEqual(r_media.status_code, 200)
                self.assertGreater(len(r_media.content), 1000)

                r_csv = client.get(f"/api/results/{seeded_run_id}/export?fmt=csv")
                self.assertEqual(r_csv.status_code, 200)
                self.assertEqual(r_csv.headers.get("X-O2-Row-Count"), "64")

                r_plugins = client.get("/api/plugins")
                self.assertEqual(r_plugins.status_code, 200)
                self.assertGreaterEqual(len(r_plugins.json()["plugins"]), 3)

    def test_app_py_unified_subcommands_help(self) -> None:
        for sub in ("--help", "build --help", "infer --help", "annotate --help", "evaluate --help", "iterate --help", "serve --help"):
            cmd = [sys.executable, str(REPO_ROOT / "app.py"), *sub.split()]
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"app.py {sub} failed: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
