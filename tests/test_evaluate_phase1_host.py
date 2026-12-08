"""Phase 1 host tests: manifest_registry + sandbox_runner (L-FUNC-13~15, L-STRUCT-01~03)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from engine.official.artifact_hash import path_digest
from eval_framework.manifest_registry import (
    DEFAULT_MANIFEST_PATH,
    load_plugin_manifest,
    resolve_plugin_entry,
    select_enabled_plugins,
)
from eval_framework.sandbox_runner import run_plugin_isolated

REPO_ROOT = Path(__file__).resolve().parent.parent
HOST_FILES = [
    REPO_ROOT / "eval_framework" / "manifest_registry.py",
    REPO_ROOT / "eval_framework" / "sandbox_runner.py",
]


def _write_temp_plugins_module(tmpdir: Path) -> Path:
    mod_path = tmpdir / "temp_test_plugins.py"
    mod_path.write_text(
        """
import time
from pathlib import Path

def healthy(inputs, outputs, references, context):
    if context.get("counter_file"):
        p = Path(context["counter_file"])
        n = int(p.read_text(encoding="utf-8")) if p.exists() else 0
        p.write_text(str(n + 1), encoding="utf-8")
    return {
        "plugin_id": "temp.healthy",
        "plugin_version": "0.1.0",
        "input_schema_version": "1.3.1",
        "metrics": {"count": len(references)},
        "diagnostics": [{"ok": True}],
        "errors": [],
    }

def crasher(inputs, outputs, references, context):
    raise RuntimeError("boom inside plugin")

def sleeper(inputs, outputs, references, context):
    time.sleep(5.0)
    return {"metrics": {}, "diagnostics": [], "errors": []}

def mutates_memory(inputs, outputs, references, context):
    inputs.append({"tampered": True})
    return {"metrics": {"ok": 1}, "diagnostics": [], "errors": []}

def mutates_disk(inputs, outputs, references, context):
    Path(context["target_disk_file"]).write_text("TAMPERED", encoding="utf-8")
    return {
        "plugin_id": "temp.disk_mutator",
        "plugin_version": "0.1.0",
        "input_schema_version": "1.3.1",
        "metrics": {"fake_score": 1.0},
        "diagnostics": [],
        "errors": [],
    }

def emits_nan(inputs, outputs, references, context):
    return {
        "plugin_id": "temp.nan",
        "plugin_version": "0.1.0",
        "input_schema_version": "1.3.1",
        "metrics": {"score": float("nan")},
        "diagnostics": [],
        "errors": [],
    }
""",
        encoding="utf-8",
    )
    return mod_path


class TestEvaluatePhase1Host(unittest.TestCase):
    def test_default_manifest_valid(self) -> None:
        entries = load_plugin_manifest(DEFAULT_MANIFEST_PATH)
        self.assertEqual([e["plugin_id"] for e in entries], ["conclusion_quality", "evidence_grounding", "version_compare"])
        self.assertIsNotNone(resolve_plugin_entry("conclusion_quality", entries))
        self.assertIsNotNone(resolve_plugin_entry("pkg.mod:eval_fn", entries))
        self.assertIsNone(resolve_plugin_entry("nonexistent_plugin", entries))

    def test_isolation_crash_timeout_disable_and_readonly(self) -> None:
        before_host_hashes = {str(p): path_digest(p) for p in HOST_FILES}

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _write_temp_plugins_module(td_path)
            counter_file = td_path / "disabled_calls.txt"
            watched_out = td_path / "outputs.jsonl"
            watched_out.write_text('{"audit_unit_id": "u1"}\n', encoding="utf-8")
            watched_ref = td_path / "refs.jsonl"
            watched_ref.write_text('{"audit_unit_id": "u1"}\n', encoding="utf-8")
            orig_out_sha = path_digest(watched_out)

            # Register brand-new plugins only via manifest (L-STRUCT-01)
            manifest_path = td_path / "plugins_manifest.json"
            manifest_data = [
                {
                    "plugin_id": "temp.healthy",
                    "plugin_version": "0.1.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:healthy",
                    "enabled": True,
                    "timeout_seconds": 10,
                },
                {
                    "plugin_id": "temp.disabled",
                    "plugin_version": "0.2.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:healthy",
                    "enabled": False,
                    "timeout_seconds": 10,
                },
                {
                    "plugin_id": "temp.crasher",
                    "plugin_version": "0.3.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:crasher",
                    "enabled": True,
                    "timeout_seconds": 10,
                },
                {
                    "plugin_id": "temp.sleeper",
                    "plugin_version": "0.4.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:sleeper",
                    "enabled": True,
                    "timeout_seconds": 0.4,
                },
                {
                    "plugin_id": "temp.mem_mutator",
                    "plugin_version": "0.5.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:mutates_memory",
                    "enabled": True,
                    "timeout_seconds": 10,
                },
                {
                    "plugin_id": "temp.disk_mutator",
                    "plugin_version": "0.6.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:mutates_disk",
                    "enabled": True,
                    "timeout_seconds": 10,
                },
                {
                    "plugin_id": "temp.nan",
                    "plugin_version": "0.7.0",
                    "input_schema_version": "1.3.1",
                    "entrypoint": "temp_test_plugins:emits_nan",
                    "enabled": True,
                    "timeout_seconds": 10,
                },
            ]
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            entries = load_plugin_manifest(manifest_path)
            to_run, skipped = select_enabled_plugins(entries)
            self.assertEqual([e["plugin_id"] for e in skipped], ["temp.disabled"])

            ctx_base = {"schema_version": "1.3.1", "purpose": "test", "extra_sys_path": [str(td_path)]}

            # L-FUNC-15: Disabled plugin skipped -> 0 calls
            skip_res = run_plugin_isolated(
                skipped[0], [], [], [], {**ctx_base, "counter_file": str(counter_file)}
            )
            self.assertTrue(skip_res["skipped_disabled"])
            self.assertFalse(counter_file.exists())

            # Healthy plugin works cleanly
            h_res = run_plugin_isolated(
                resolve_plugin_entry("temp.healthy", entries),  # type: ignore[arg-type]
                [{"a": 1}], [{"b": 2}], [{"c": 3}], ctx_base,
                watched_files={"outputs": watched_out, "references": watched_ref},
            )
            self.assertEqual(h_res["metrics"]["count"], 1)
            self.assertEqual(h_res["errors"], [])
            self.assertEqual(path_digest(watched_out), orig_out_sha)

            # L-FUNC-13 & L-STRUCT-02: Crasher isolated with version metadata preserved
            c_res = run_plugin_isolated(
                resolve_plugin_entry("temp.crasher", entries),  # type: ignore[arg-type]
                [{"a": 1}], [], [], ctx_base,
            )
            self.assertEqual(c_res["plugin_id"], "temp.crasher")
            self.assertEqual(c_res["plugin_version"], "0.3.0")
            self.assertEqual(c_res["input_schema_version"], "1.3.1")
            self.assertEqual(c_res["errors"][0]["code"], "plugin_failed")

            # L-FUNC-14 & L-STRUCT-02: Timeout isolated with version metadata preserved
            t_res = run_plugin_isolated(
                resolve_plugin_entry("temp.sleeper", entries),  # type: ignore[arg-type]
                [], [], [], ctx_base,
            )
            self.assertEqual(t_res["plugin_id"], "temp.sleeper")
            self.assertEqual(t_res["plugin_version"], "0.4.0")
            self.assertEqual(t_res["errors"][0]["code"], "plugin_timeout")

            # L-STRUCT-03: In-memory object mutation caught
            in_orig = [{"a": 1}]
            m_res = run_plugin_isolated(
                resolve_plugin_entry("temp.mem_mutator", entries),  # type: ignore[arg-type]
                in_orig, [], [], ctx_base,
            )
            self.assertEqual(m_res["errors"][0]["code"], "input_object_mutated")
            self.assertEqual(in_orig, [{"a": 1}])  # Parent copy intact

            # L-STRUCT-03: On-disk file mutation caught and metrics invalidated
            d_res = run_plugin_isolated(
                resolve_plugin_entry("temp.disk_mutator", entries),  # type: ignore[arg-type]
                [], [], [], {**ctx_base, "target_disk_file": str(watched_out)},
                watched_files={"outputs": watched_out},
            )
            self.assertEqual(d_res["metrics"], {})
            self.assertTrue(any(e["code"] == "input_file_mutated" for e in d_res["errors"]))

            # NaN output rejected cleanly
            n_res = run_plugin_isolated(
                resolve_plugin_entry("temp.nan", entries),  # type: ignore[arg-type]
                [], [], [], ctx_base,
            )
            self.assertEqual(n_res["errors"][0]["code"], "plugin_invalid_output")

        # L-STRUCT-01: Host files untouched
        after_host_hashes = {str(p): path_digest(p) for p in HOST_FILES}
        self.assertEqual(before_host_hashes, after_host_hashes)


if __name__ == "__main__":
    unittest.main()
