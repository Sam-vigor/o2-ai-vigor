"""Module 2: Isolated subprocess plugin runner with timeout, memory & disk read-only SHA256 audit.

Pure deterministic Python. Ensures:
  - Fault isolation (plugin crash/timeout/invalid JSON never halts other plugins)
  - Read-only enforcement on both in-process arguments and on-disk files via SHA256 snapshots
  - Guaranteed version metadata (plugin_id, plugin_version, input_schema_version) on all reports
  - Strictly finite numeric values (no NaN/Infinity)
"""

from __future__ import annotations

import importlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from engine.official import contracts
from engine.official.artifact_hash import path_digest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _has_non_finite_number(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_non_finite_number(k) or _has_non_finite_number(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_has_non_finite_number(x) for x in obj)
    return False


def snapshot_file_hashes(file_paths: dict[str, Path | None]) -> dict[str, str]:
    """Record SHA256 digests of all provided existing regular files before plugin execution."""
    digests: dict[str, str] = {}
    for label, p in file_paths.items():
        if p is None:
            continue
        path_obj = Path(p)
        if path_obj.exists():
            digests[label] = path_digest(path_obj)
    return digests


def verify_file_hashes_unchanged(
    before_hashes: dict[str, str],
    file_paths: dict[str, Path | None],
) -> list[dict[str, str]]:
    """Verify every snapshotted file on disk has an identical SHA256 digest after execution."""
    faults: list[dict[str, str]] = []
    for label, old_sha in before_hashes.items():
        p = file_paths.get(label)
        if p is None:
            continue
        path_obj = Path(p)
        if not path_obj.exists():
            faults.append(
                {
                    "code": "input_file_mutated",
                    "detail": f"File '{label}' ({path_obj}) disappeared or was deleted during plugin execution",
                }
            )
            continue
        new_sha = path_digest(path_obj)
        if new_sha != old_sha:
            faults.append(
                {
                    "code": "input_file_mutated",
                    "detail": (
                        f"File '{label}' ({path_obj}) SHA256 changed from {old_sha[:12]}... "
                        f"to {new_sha[:12]}... during plugin execution"
                    ),
                }
            )
    return faults


def make_fault_report(entry: dict[str, Any], code: str, detail: str = "") -> dict[str, Any]:
    """Construct a strict 6-field PluginReportContract fault report preserving version metadata."""
    err_obj: dict[str, Any] = {"code": code}
    if detail:
        err_obj["detail"] = detail
    return {
        "plugin_id": str(entry.get("plugin_id") or "unknown"),
        "plugin_version": str(entry.get("plugin_version") or "unknown"),
        "input_schema_version": str(entry.get("input_schema_version") or "1.3.1"),
        "metrics": {},
        "diagnostics": [],
        "errors": [err_obj],
    }


def validate_plugin_report(obj: Any, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Validate plugin output contract and auto-fill missing version metadata."""
    if not isinstance(obj, dict):
        return None, "plugin_invalid_output"
    metrics = obj.get("metrics")
    if not isinstance(metrics, dict):
        return None, "plugin_invalid_output"
    diagnostics = obj.get("diagnostics", [])
    errors = obj.get("errors", [])
    if not isinstance(diagnostics, list) or not isinstance(errors, list):
        return None, "plugin_invalid_output"
    if _has_non_finite_number(obj):
        return None, "plugin_invalid_output"

    normalized = dict(obj)
    if not contracts.nonempty(normalized.get("plugin_id"), 256):
        normalized["plugin_id"] = str(entry.get("plugin_id") or "unknown")
    if not contracts.nonempty(normalized.get("plugin_version"), 128):
        normalized["plugin_version"] = str(entry.get("plugin_version") or "unknown")
    if not contracts.nonempty(normalized.get("input_schema_version"), 64):
        normalized["input_schema_version"] = str(entry.get("input_schema_version") or "1.3.1")
    normalized["diagnostics"] = diagnostics
    normalized["errors"] = errors
    return normalized, None


def run_plugin_isolated(
    entry: dict[str, Any],
    inputs: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    references: list[dict[str, Any]],
    context: dict[str, Any],
    watched_files: dict[str, Path | None] | None = None,
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Execute one plugin in an isolated Python subprocess with timeout & read-only audits."""
    if entry.get("enabled") is False:
        return {
            "plugin_id": str(entry.get("plugin_id") or "unknown"),
            "plugin_version": str(entry.get("plugin_version") or "unknown"),
            "input_schema_version": str(entry.get("input_schema_version") or "1.3.1"),
            "skipped_disabled": True,
            "metrics": {},
            "diagnostics": [],
            "errors": [],
        }

    before_hashes = snapshot_file_hashes(watched_files) if watched_files else {}

    timeout: float | None = timeout_override
    if timeout is None:
        env_to = os.environ.get("PLUGIN_TIMEOUT_SECONDS", "").strip()
        if env_to:
            try:
                timeout = float(env_to)
            except ValueError:
                timeout = None
    if timeout is None:
        raw_to = entry.get("timeout_seconds")
        timeout = float(raw_to) if isinstance(raw_to, (int, float)) else None

    envelope = {
        "entrypoint": entry["entrypoint"],
        "inputs": inputs,
        "outputs": outputs,
        "references": references,
        "context": context,
    }
    payload_text = json.dumps(envelope, ensure_ascii=False, allow_nan=False)

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str

    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--worker"],
            input=payload_text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=timeout,
            cwd=str(REPO_ROOT),
            env=env,
        )
    except subprocess.TimeoutExpired:
        report = make_fault_report(entry, "plugin_timeout", f"Plugin exceeded timeout={timeout}s")
        if before_hashes and watched_files:
            report["errors"].extend(verify_file_hashes_unchanged(before_hashes, watched_files))
        return report

    if proc.returncode != 0:
        stderr_tail = (proc.stderr or "")[-1000:]
        if "__INPUT_OBJECT_MUTATED__" in stderr_tail:
            report = make_fault_report(entry, "input_object_mutated", "Plugin mutated read-only input objects")
        elif "__PLUGIN_INVALID_OUTPUT__" in stderr_tail:
            report = make_fault_report(entry, "plugin_invalid_output", stderr_tail)
        else:
            report = make_fault_report(entry, "plugin_failed", stderr_tail)
        if before_hashes and watched_files:
            report["errors"].extend(verify_file_hashes_unchanged(before_hashes, watched_files))
        return report

    try:
        parsed = contracts.strict_loads(proc.stdout)
    except Exception as exc:
        report = make_fault_report(entry, "plugin_invalid_output", f"Invalid plugin JSON output: {exc}")
        if before_hashes and watched_files:
            report["errors"].extend(verify_file_hashes_unchanged(before_hashes, watched_files))
        return report

    normalized, err_code = validate_plugin_report(parsed, entry)
    if normalized is None:
        report = make_fault_report(entry, err_code or "plugin_invalid_output", "Plugin report failed contract checks")
        if before_hashes and watched_files:
            report["errors"].extend(verify_file_hashes_unchanged(before_hashes, watched_files))
        return report

    if before_hashes and watched_files:
        disk_faults = verify_file_hashes_unchanged(before_hashes, watched_files)
        if disk_faults:
            normalized["metrics"] = {}
            normalized["errors"] = list(normalized.get("errors", [])) + disk_faults

    return normalized


def _worker_main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    payload = json.load(sys.stdin)
    ctx = payload.get("context") or {}
    for p in ctx.get("extra_sys_path") or []:
        if isinstance(p, str) and p not in sys.path:
            sys.path.insert(0, p)

    module_name, func_name = payload["entrypoint"].rsplit(":", 1)
    fn = getattr(importlib.import_module(module_name), func_name)

    args = [payload["inputs"], payload["outputs"], payload["references"], payload["context"]]
    before = json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False)
    result = fn(*args)
    after = json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if after != before:
        sys.stderr.write("__INPUT_OBJECT_MUTATED__: Plugin mutated read-only input objects\n")
        sys.exit(3)

    try:
        out_text = json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        sys.stderr.write(f"__PLUGIN_INVALID_OUTPUT__: {exc}\n")
        sys.exit(4)

    sys.stdout.write(out_text)


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _worker_main()
