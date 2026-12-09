"""Unit tests for infer Phase 1: exceptions, verified BUILD_DIR loader, and versioned cache."""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from engine.official.artifact_hash import path_digest
from runtime.cache import VersionedCache
from runtime.exceptions import (
    ArtifactBindingError,
    AuditRuntimeError,
    InputContractError,
    MediaIOError,
    OutputContractError,
    PerceptionToolError,
    SopExecutionError,
)
from runtime.loader import load_and_verify_build_dir, validate_and_resolve_task
from tests.test_paths import (
    BASELINE_BUILD_DIR,
    DEV_INPUTS_DIR,
    REPO_ROOT,
    has_baseline_build,
    has_data_pack,
)


class TestInferPhase1ExceptionsLoaderCache(unittest.TestCase):
    def test_exception_taxonomy_and_envelope(self) -> None:
        exc = SopExecutionError(
            "参数类型不匹配",
            error_code="ERR_SOP_EXEC_PARAM_TYPE_MISMATCH",
            upstream_ref={
                "rule_key": "B001@3.1",
                "artifact_sha256": "abc123",
                "step_id": "check_carrier",
                "cap_ref": "cap.carrier_threshold@1.0.0",
            },
        )
        env = exc.to_envelope()
        self.assertEqual(env["error_class"], "SopExecutionError")
        self.assertEqual(env["error_code"], "ERR_SOP_EXEC_PARAM_TYPE_MISMATCH")
        self.assertFalse(env["retryable"])
        self.assertTrue(env["dag_traceable"])
        self.assertEqual(env["upstream_ref"]["rule_key"], "B001@3.1")
        self.assertIsNone(env["upstream_ref"]["material_id"])

        for cls in (
            InputContractError,
            ArtifactBindingError,
            MediaIOError,
            PerceptionToolError,
            SopExecutionError,
            OutputContractError,
        ):
            self.assertTrue(issubclass(cls, AuditRuntimeError))

    @unittest.skipUnless(has_baseline_build(), "Requires sealed baseline build")
    def test_load_and_verify_real_baseline_build_and_tamper_detection(self) -> None:
        self.assertTrue(BASELINE_BUILD_DIR.is_dir(), "runs/baseline_build must exist")
        bundle = load_and_verify_build_dir(BASELINE_BUILD_DIR, verify_hashes=True)
        self.assertEqual(len(bundle["rules_by_key"]), 62)
        self.assertEqual(bundle["root_sha256"], path_digest(BASELINE_BUILD_DIR))
        self.assertIn(("B001", "3.0"), bundle["rules_by_key"])
        self.assertIn(("B001", "3.1"), bundle["rules_by_key"])

        # Copy baseline to temp dir and tamper 1 byte of B001@3.0.json -> MUST fail hash check
        tmp = Path(tempfile.mkdtemp(prefix="o2_loader_tamper_"))
        try:
            copy_dir = tmp / "tampered_build"
            shutil.copytree(BASELINE_BUILD_DIR, copy_dir)
            target = copy_dir / "engine" / "rules" / "B001@3.0.json"
            target.write_text(target.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaises(ArtifactBindingError) as ctx:
                load_and_verify_build_dir(copy_dir, verify_hashes=True)
            self.assertEqual(ctx.exception.error_code, "ERR_ARTIFACT_HASH_MISMATCH")
            self.assertTrue(ctx.exception.dag_traceable)
            self.assertEqual(ctx.exception.upstream_ref["rule_key"], "B001@3.0")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @unittest.skipUnless(has_baseline_build() and has_data_pack(), "Requires baseline build and external data pack")
    def test_validate_and_resolve_real_dev_tasks_and_security_blocks(self) -> None:
        bundle = load_and_verify_build_dir(BASELINE_BUILD_DIR, verify_hashes=False)
        dev_rows = [
            json.loads(line)
            for line in (DEV_INPUTS_DIR / "audit_inputs.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        b001_30_task = next(t for t in dev_rows if t["rule_id"] == "B001" and t["rule_version"] == "3.0")
        b001_31_task = next(t for t in dev_rows if t["rule_id"] == "B001" and t["rule_version"] == "3.1")

        ctx30 = validate_and_resolve_task(b001_30_task, DEV_INPUTS_DIR, bundle)
        ctx31 = validate_and_resolve_task(b001_31_task, DEV_INPUTS_DIR, bundle)

        self.assertEqual(ctx30["rule_key"], "B001@3.0")
        self.assertEqual(ctx31["rule_key"], "B001@3.1")
        self.assertNotEqual(ctx30["artifact_version"], ctx31["artifact_version"])
        self.assertNotEqual(ctx30["cache_key"], ctx31["cache_key"])
        self.assertTrue(all(len(m["bytes_sha256"]) == 64 for m in ctx30["materials"]))

        # Same exact materials under B001@3.0 vs B001@3.1 must STILL produce distinct cache keys
        same_mat_31 = copy.deepcopy(b001_30_task)
        same_mat_31["rule_version"] = "3.1"
        ctx_same_31 = validate_and_resolve_task(same_mat_31, DEV_INPUTS_DIR, bundle)
        self.assertNotEqual(ctx30["cache_key"], ctx_same_31["cache_key"])

        # Non-existent version must raise ArtifactBindingError (never fallback to 3.1)
        bad_ver_task = copy.deepcopy(b001_30_task)
        bad_ver_task["rule_version"] = "9.9"
        with self.assertRaises(ArtifactBindingError) as ver_ctx:
            validate_and_resolve_task(bad_ver_task, DEV_INPUTS_DIR, bundle)
        self.assertEqual(ver_ctx.exception.error_code, "ERR_ARTIFACT_RULE_VERSION_NOT_FOUND")

        # Unsafe path traversal must raise InputContractError
        escape_task = copy.deepcopy(b001_30_task)
        escape_task["materials"][0]["relative_path"] = "../outside.png"
        with self.assertRaises(InputContractError):
            validate_and_resolve_task(escape_task, DEV_INPUTS_DIR, bundle)

        # Missing image file must raise MediaIOError
        missing_task = copy.deepcopy(b001_30_task)
        missing_task["materials"][0]["relative_path"] = "assets/does_not_exist/none.png"
        with self.assertRaises(MediaIOError) as media_ctx:
            validate_and_resolve_task(missing_task, DEV_INPUTS_DIR, bundle)
        self.assertEqual(media_ctx.exception.error_code, "ERR_MEDIA_FILE_MISSING")

    def test_versioned_cache_isolation_and_disk_persistence(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="o2_cache_test_"))
        try:
            cache = VersionedCache(cache_dir=tmp)
            k30 = "B001@3.0:sha30:meta1:mat1"
            k31 = "B001@3.1:sha31:meta1:mat1"

            cache.set(k30, {"label": "pass", "threshold": 100})
            self.assertIsNone(cache.get(k31))

            got30 = cache.get(k30)
            self.assertEqual(got30, {"label": "pass", "threshold": 100})
            # Mutating returned dict must not mutate cached value
            got30["label"] = "mutated"
            self.assertEqual(cache.get(k30)["label"], "pass")

            # Reload from disk in fresh instance
            cache2 = VersionedCache(cache_dir=tmp)
            self.assertEqual(cache2.get(k30), {"label": "pass", "threshold": 100})
            self.assertIsNone(cache2.get(k31))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
