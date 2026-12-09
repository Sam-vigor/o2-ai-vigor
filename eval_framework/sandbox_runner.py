"""Module 2: Isolated subprocess plugin runner with timeout, stdout isolation & true read-only enforcement.

Pure deterministic Python. Ensures:
  - Fault isolation (plugin crash/timeout/invalid JSON/stdout noise never halts other plugins)
  - True read-only protection on original watched files BEFORE any disk modification happens
    (chmod 0o444 + worker write/delete syscall guard + post-run SHA256 verification)
  - Separate result file channel so plugin print() debug output on stdout cannot corrupt JSON
  - Guaranteed version metadata (plugin_id, plugin_version, input_schema_version) on all reports
  - Strictly finite numeric values (no NaN/Infinity)
"""

from __future__ import annotations

import builtins
import importlib
import io
import json
import math
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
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


def _install_readonly_fs_guard(protected_paths: list[str], flag_file: str | None) -> None:
    """Block any write/truncate/append/delete calls targeting protected files inside worker."""
    norm_targets: set[str] = set()
    for raw_p in protected_paths:
        try:
            norm_targets.add(os.path.normcase(os.path.abspath(os.path.realpath(raw_p))))
        except Exception:
            norm_targets.add(os.path.normcase(os.path.abspath(raw_p)))
    if not norm_targets:
        return

    def _is_protected(file_arg: Any) -> bool:
        if isinstance(file_arg, int):
            return False
        try:
            fs_p = os.fspath(file_arg)
            cand = os.path.normcase(os.path.abspath(os.path.realpath(fs_p)))
            return cand in norm_targets
        except Exception:
            return False

    def _record_and_raise(action: str, file_arg: Any) -> None:
        msg = f"__INPUT_FILE_MUTATION_BLOCKED__: Blocked {action} on read-only file {file_arg}"
        if flag_file:
            try:
                with builtins_open_orig(flag_file, "a", encoding="utf-8") as fp:
                    fp.write(msg + "\n")
            except Exception:
                pass
        raise PermissionError(msg)

    builtins_open_orig = builtins.open
    io_open_orig = io.open
    os_open_orig = os.open
    os_remove_orig = os.remove
    os_unlink_orig = os.unlink
    os_replace_orig = os.replace
    os_rename_orig = os.rename
    path_write_text_orig = pathlib.Path.write_text
    path_write_bytes_orig = pathlib.Path.write_bytes
    path_unlink_orig = pathlib.Path.unlink
    path_open_orig = pathlib.Path.open

    def _mode_is_write(mode: Any) -> bool:
        if isinstance(mode, str):
            return any(ch in mode for ch in ("w", "a", "x", "+"))
        return False

    def guarded_open(file, mode="r", *args, **kwargs):
        if _mode_is_write(mode) and _is_protected(file):
            _record_and_raise(f"open(mode={mode!r})", file)
        return builtins_open_orig(file, mode, *args, **kwargs)

    def guarded_io_open(file, mode="r", *args, **kwargs):
        if _mode_is_write(mode) and _is_protected(file):
            _record_and_raise(f"io.open(mode={mode!r})", file)
        return io_open_orig(file, mode, *args, **kwargs)

    def guarded_os_open(path, flags, *args, **kwargs):
        write_mask = getattr(os, "O_WRONLY", 1) | getattr(os, "O_RDWR", 2) | getattr(os, "O_APPEND", 8) | getattr(os, "O_CREAT", 256) | getattr(os, "O_TRUNC", 512)
        if (flags & write_mask) and _is_protected(path):
            _record_and_raise("os.open(write)", path)
        return os_open_orig(path, flags, *args, **kwargs)

    def guarded_remove(path, *args, **kwargs):
        if _is_protected(path):
            _record_and_raise("os.remove", path)
        return os_remove_orig(path, *args, **kwargs)

    def guarded_unlink(path, *args, **kwargs):
        if _is_protected(path):
            _record_and_raise("os.unlink", path)
        return os_unlink_orig(path, *args, **kwargs)

    def guarded_replace(src, dst, *args, **kwargs):
        if _is_protected(src) or _is_protected(dst):
            _record_and_raise("os.replace", f"{src}->{dst}")
        return os_replace_orig(src, dst, *args, **kwargs)

    def guarded_rename(src, dst, *args, **kwargs):
        if _is_protected(src) or _is_protected(dst):
            _record_and_raise("os.rename", f"{src}->{dst}")
        return os_rename_orig(src, dst, *args, **kwargs)

    def guarded_path_write_text(self, *args, **kwargs):
        if _is_protected(self):
            _record_and_raise("Path.write_text", self)
        return path_write_text_orig(self, *args, **kwargs)

    def guarded_path_write_bytes(self, *args, **kwargs):
        if _is_protected(self):
            _record_and_raise("Path.write_bytes", self)
        return path_write_bytes_orig(self, *args, **kwargs)

    def guarded_path_unlink(self, *args, **kwargs):
        if _is_protected(self):
            _record_and_raise("Path.unlink", self)
        return path_unlink_orig(self, *args, **kwargs)

    def guarded_path_open(self, mode="r", *args, **kwargs):
        if _mode_is_write(mode) and _is_protected(self):
            _record_and_raise(f"Path.open(mode={mode!r})", self)
        return path_open_orig(self, mode, *args, **kwargs)

    builtins.open = guarded_open  # type: ignore[assignment]
    io.open = guarded_io_open  # type: ignore[assignment]
    os.open = guarded_os_open  # type: ignore[assignment]
    os.remove = guarded_remove  # type: ignore[assignment]
    os.unlink = guarded_unlink  # type: ignore[assignment]
    os.replace = guarded_replace  # type: ignore[assignment]
    os.rename = guarded_rename  # type: ignore[assignment]
    pathlib.Path.write_text = guarded_path_write_text  # type: ignore[method-assign]
    pathlib.Path.write_bytes = guarded_path_write_bytes  # type: ignore[method-assign]
    pathlib.Path.unlink = guarded_path_unlink  # type: ignore[method-assign]
    pathlib.Path.open = guarded_path_open  # type: ignore[method-assign]


def run_plugin_isolated(
    entry: dict[str, Any],
    inputs: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    references: list[dict[str, Any]],
    context: dict[str, Any],
    watched_files: dict[str, Path | None] | None = None,
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Execute one plugin in an isolated Python subprocess with timeout & true read-only enforcement."""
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
        "context": {**context, "runtime_budget_seconds": max(0.01, timeout * 0.8) if timeout else 240},
    }
    payload_text = json.dumps(envelope, ensure_ascii=False, allow_nan=False)

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str

    protected_list = [
        str(Path(p).resolve())
        for p in (watched_files or {}).values()
        if p is not None
    ]
    env["_O2_PROTECTED_FILES"] = json.dumps(protected_list, ensure_ascii=False)

    tmp_dir = Path(tempfile.mkdtemp(prefix="o2_plugin_io_"))
    result_file = tmp_dir / "result.json"
    mutation_flag_file = tmp_dir / "mutation_attempt.log"
    env["_O2_MUTATION_FLAG_FILE"] = str(mutation_flag_file)

    # Temporarily mark watched files OS read-only (0o444) and always restore in finally
    saved_modes: list[tuple[Path, int]] = []
    for p in (watched_files or {}).values():
        if p is None:
            continue
        po = Path(p)
        if po.exists() and po.is_file():
            try:
                st = po.stat()
                saved_modes.append((po, st.st_mode))
                os.chmod(po, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            except OSError:
                pass

    try:
        try:
            proc = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", "--result-file", str(result_file)],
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

        mutation_attempted = mutation_flag_file.is_file() and bool(mutation_flag_file.read_text(encoding="utf-8", errors="ignore").strip())
        mutation_detail = mutation_flag_file.read_text(encoding="utf-8", errors="ignore").strip()[:400] if mutation_attempted else ""

        if proc.returncode != 0:
            stderr_tail = (proc.stderr or "")[-1000:]
            if "__INPUT_FILE_MUTATION_BLOCKED__" in stderr_tail or mutation_attempted:
                report = make_fault_report(
                    entry,
                    "input_file_mutated",
                    mutation_detail or "Plugin attempted to modify read-only input/reference/output file on disk",
                )
            elif "__INPUT_OBJECT_MUTATED__" in stderr_tail:
                report = make_fault_report(entry, "input_object_mutated", "Plugin mutated read-only input objects")
            elif "__PLUGIN_INVALID_OUTPUT__" in stderr_tail:
                report = make_fault_report(entry, "plugin_invalid_output", stderr_tail)
            else:
                report = make_fault_report(entry, "plugin_failed", stderr_tail)
            if before_hashes and watched_files:
                report["errors"].extend(verify_file_hashes_unchanged(before_hashes, watched_files))
            return report

        try:
            if not result_file.is_file():
                raise ValueError("Worker exited 0 without writing result file")
            parsed = contracts.strict_loads(result_file.read_text(encoding="utf-8"))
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

        if mutation_attempted:
            normalized["metrics"] = {}
            normalized["errors"] = list(normalized.get("errors", [])) + [
                {"code": "input_file_mutated", "detail": mutation_detail or "Blocked write to read-only file"}
            ]

        if before_hashes and watched_files:
            disk_faults = verify_file_hashes_unchanged(before_hashes, watched_files)
            if disk_faults:
                normalized["metrics"] = {}
                normalized["errors"] = list(normalized.get("errors", [])) + disk_faults

        return normalized
    finally:
        for po, mode in saved_modes:
            try:
                os.chmod(po, mode)
            except OSError:
                pass
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _worker_main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    result_file_path: str | None = None
    if "--result-file" in sys.argv:
        idx = sys.argv.index("--result-file")
        if idx + 1 < len(sys.argv):
            result_file_path = sys.argv[idx + 1]

    protected_raw = os.environ.get("_O2_PROTECTED_FILES", "[]")
    try:
        protected_files = json.loads(protected_raw)
        if not isinstance(protected_files, list):
            protected_files = []
    except Exception:
        protected_files = []
    _install_readonly_fs_guard(
        [str(x) for x in protected_files],
        os.environ.get("_O2_MUTATION_FLAG_FILE"),
    )

    payload = json.load(sys.stdin)
    ctx = payload.get("context") or {}
    for p in ctx.get("extra_sys_path") or []:
        if isinstance(p, str) and p not in sys.path:
            sys.path.insert(0, p)

    module_name, func_name = payload["entrypoint"].rsplit(":", 1)
    fn = getattr(importlib.import_module(module_name), func_name)

    args = [payload["inputs"], payload["outputs"], payload["references"], payload["context"]]
    before = json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False)

    # Redirect plugin stdout -> stderr so OCR/debug print() statements cannot corrupt JSON report
    orig_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        result = fn(*args)
    finally:
        sys.stdout = orig_stdout

    after = json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if after != before:
        sys.stderr.write("__INPUT_OBJECT_MUTATED__: Plugin mutated read-only input objects\n")
        sys.exit(3)

    try:
        out_text = json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        sys.stderr.write(f"__PLUGIN_INVALID_OUTPUT__: {exc}\n")
        sys.exit(4)

    if result_file_path:
        with open(result_file_path, "w", encoding="utf-8") as rf:
            rf.write(out_text)
    else:
        sys.stdout.write(out_text)


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _worker_main()
