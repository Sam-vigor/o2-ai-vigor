"""Phase 3 E2E & label isolation (L-STRUCT-04) acceptance tests for evaluate."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from engine.official.artifact_hash import path_digest
from eval_framework.cli_evaluate import main as eval_main, run_batch_plugins

REPO_ROOT = Path(__file__).resolve().parent.parent
DEV_DIR = Path(r"e:\Desktop\SHIEYIN比赛\产品审核官\赛题数据\O2_AI商品审核官_资料包\03_公开开发集")
DEV_INPUTS = DEV_DIR / "inputs" / "audit_inputs.jsonl"
DEV_REFS = DEV_DIR / "references" / "audit_gold.jsonl"
DEV_PREDS = DEV_DIR / "reference_predictions.jsonl"


class TestEvaluatePhase3E2EAndIsolation(unittest.TestCase):
    def test_l_struct_04_zero_reference_leakage_in_builder_and_runtime(self) -> None:
        """Verify builder/ and runtime/ NEVER import eval_framework/eval_plugins or read gold labels."""
        forbidden_modules = {"eval_framework", "eval_plugins", "engine.official.quality"}
        forbidden_literals = ("audit_gold.jsonl", "annotation_gold.jsonl")

        for pkg in ("builder", "runtime"):
            for py_file in (REPO_ROOT / pkg).rglob("*.py"):
                source = py_file.read_text(encoding="utf-8")
                for lit in forbidden_literals:
                    self.assertNotIn(lit, source, f"{py_file} references forbidden gold file {lit}")
                tree = ast.parse(source, filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            for fb in forbidden_modules:
                                self.assertFalse(
                                    alias.name == fb or alias.name.startswith(fb + "."),
                                    f"{py_file} imports forbidden eval module {alias.name}",
                                )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        for fb in forbidden_modules:
                            self.assertFalse(
                                node.module == fb or node.module.startswith(fb + "."),
                                f"{py_file} imports forbidden eval module {node.module}",
                            )

    def test_cli_single_plugins_and_unknown_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            out_cq = td_p / "cq_report.json"
            rc = eval_main(
                [
                    "evaluate",
                    "--plugin",
                    "conclusion_quality",
                    "--inputs",
                    str(DEV_INPUTS),
                    "--outputs",
                    str(DEV_PREDS),
                    "--references",
                    str(DEV_REFS),
                    "--out",
                    str(out_cq),
                ]
            )
            self.assertEqual(rc, 0)
            rep_cq = json.loads(out_cq.read_text(encoding="utf-8"))
            self.assertEqual(rep_cq["plugin_id"], "conclusion_quality")
            self.assertEqual(rep_cq["input_schema_version"], "1.3.1")
            self.assertEqual(rep_cq["metrics"]["all"], 64)
            self.assertEqual(rep_cq["errors"], [])

            # Direct module:function spec (compatible with official CLI convention)
            out_direct = td_p / "direct_report.json"
            rc2 = eval_main(
                [
                    "evaluate",
                    "--plugin",
                    "eval_plugins.conclusion_quality:evaluate",
                    "--inputs",
                    str(DEV_INPUTS),
                    "--outputs",
                    str(DEV_PREDS),
                    "--references",
                    str(DEV_REFS),
                    "--out",
                    str(out_direct),
                ]
            )
            self.assertEqual(rc2, 0)

            # version_compare via CLI
            out_vc = td_p / "vc_report.json"
            rc3 = eval_main(
                [
                    "evaluate",
                    "--plugin",
                    "version_compare",
                    "--inputs",
                    str(DEV_INPUTS),
                    "--outputs",
                    str(DEV_PREDS),
                    "--references",
                    str(DEV_REFS),
                    "--baseline-outputs",
                    str(DEV_PREDS),
                    "--out",
                    str(out_vc),
                ]
            )
            self.assertEqual(rc3, 0)
            rep_vc = json.loads(out_vc.read_text(encoding="utf-8"))
            self.assertEqual(rep_vc["metrics"]["fixed_count"], 0)
            self.assertEqual(rep_vc["metrics"]["regressed_count"], 0)
            self.assertEqual(rep_vc["metrics"]["unchanged_count"], 64)

            # Unknown plugin returns non-zero & plugin_not_found
            out_missing = td_p / "missing_plugin.json"
            rc4 = eval_main(
                [
                    "evaluate",
                    "--plugin",
                    "does_not_exist",
                    "--inputs",
                    str(DEV_INPUTS),
                    "--outputs",
                    str(DEV_PREDS),
                    "--references",
                    str(DEV_REFS),
                    "--out",
                    str(out_missing),
                ]
            )
            self.assertEqual(rc4, 1)
            rep_m = json.loads(out_missing.read_text(encoding="utf-8"))
            self.assertEqual(rep_m["errors"][0]["code"], "plugin_not_found")

    def test_batch_isolation_continues_past_crash_and_timeout(self) -> None:
        framework_files = list((REPO_ROOT / "eval_framework").glob("*.py"))
        before_hashes = {str(p): path_digest(p) for p in framework_files}

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            manifest = td_p / "manifest.json"
            manifest.write_text(
                json.dumps(
                    [
                        {
                            "plugin_id": "crasher",
                            "plugin_version": "0.1.0",
                            "input_schema_version": "1.3.1",
                            "entrypoint": "eval_plugins.version_compare:evaluate",
                            "enabled": True,
                            "timeout_seconds": 10,
                        },
                        {
                            "plugin_id": "disabled_one",
                            "plugin_version": "0.1.0",
                            "input_schema_version": "1.3.1",
                            "entrypoint": "eval_plugins.conclusion_quality:evaluate",
                            "enabled": False,
                            "timeout_seconds": 10,
                        },
                        {
                            "plugin_id": "conclusion_quality",
                            "plugin_version": "1.0.0",
                            "input_schema_version": "1.3.1",
                            "entrypoint": "eval_plugins.conclusion_quality:evaluate",
                            "enabled": True,
                            "timeout_seconds": 30,
                        },
                    ]
                ),
                encoding="utf-8",
            )
            summary = run_batch_plugins(
                manifest_path=manifest,
                inputs_path=DEV_INPUTS,
                outputs_path=DEV_PREDS,
                references_path=DEV_REFS,
                out_dir=td_p / "batch_out",
            )
            self.assertTrue(summary["read_only_audit"]["passed"])
            self.assertEqual(summary["skipped_disabled_plugins"], ["disabled_one"])
            self.assertEqual(summary["call_counts"]["disabled_one"], 0)
            self.assertEqual(summary["call_counts"]["conclusion_quality"], 1)
            # First plugin errored (missing baseline_outputs), yet healthy second plugin completed!
            self.assertTrue(bool(summary["reports_by_plugin"]["crasher"]["errors"]))
            self.assertEqual(summary["reports_by_plugin"]["conclusion_quality"]["metrics"]["all"], 64)

        after_hashes = {str(p): path_digest(p) for p in framework_files}
        self.assertEqual(before_hashes, after_hashes)


if __name__ == "__main__":
    unittest.main()
