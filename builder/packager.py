"""Ledger CSV exporter and two-phase self-reference-free directory sealer (Module 6).

Strictly follows:
- Official 60条建设台账模板.csv (11 columns, R001-R060)
- Official 产物目录哈希规范.md & engine/official/artifact_hash.py (path_digest)
"""

from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path
from typing import Any

from builder.policy_builder import _strip_secrets
from engine.official.artifact_hash import path_digest

LEDGER_60_COLUMNS = [
    "rule_id",
    "rule_version",
    "build_status",
    "artifact_version",
    "artifact_sha256",
    "trace_path",
    "shared_capabilities",
    "build_seconds",
    "manual_edit_count",
    "accuracy",
    "machine_review_rate",
]

_JUNK_NAMES = {".DS_Store", "Thumbs.db"}
_JUNK_SUFFIXES = {".pyc", ".pyo", ".tmp"}


def clean_junk_and_verify_safe(root: Path) -> None:
    """Recursively remove OS/Python junk files and reject any symlinks inside root."""
    root_path = Path(root).resolve()
    if root_path.is_symlink():
        raise ValueError(f"构建目录不能是符号链接: {root_path}")
    if not root_path.is_dir():
        raise FileNotFoundError(f"构建目录不存在: {root_path}")

    # Remove __pycache__ directories and junk files first
    for p in sorted(root_path.rglob("*"), reverse=True):
        if p.is_symlink():
            raise ValueError(f"构建目录禁止包含符号链接: {p}")
        if p.is_dir() and p.name == "__pycache__":
            shutil.rmtree(p)
        elif p.is_file() and (p.name in _JUNK_NAMES or p.suffix in _JUNK_SUFFIXES):
            p.unlink()

    # Final safety pass ensuring all remaining paths stay inside root_path
    for p in root_path.rglob("*"):
        if p.is_symlink():
            raise ValueError(f"构建目录禁止包含符号链接: {p}")
        resolved = p.resolve()
        try:
            resolved.relative_to(root_path)
        except ValueError as exc:
            raise ValueError(f"检测到越界路径: {p}") from exc


def export_ledger_60(
    rule_records: dict[str, dict[str, Any]],
    out_csv: Path,
) -> None:
    """Export exactly R001-R060 (60 rows) matching official 11-column CSV template."""
    out_path = Path(out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Index by rule_id (preferring version 3.0 if multiple)
    by_rid: dict[str, dict[str, Any]] = {}
    for rec in rule_records.values():
        rid = str(rec.get("rule_id", ""))
        if rid and (rid not in by_rid or str(rec.get("rule_version")) == "3.0"):
            by_rid[rid] = rec

    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LEDGER_60_COLUMNS)
        writer.writeheader()
        for i in range(1, 61):
            rid = f"R{i:03d}"
            rec = by_rid.get(rid, {})
            caps = rec.get("shared_capabilities", [])
            if isinstance(caps, list):
                caps_str = ";".join(str(c) for c in caps)
            else:
                caps_str = str(caps or "")

            bsec = rec.get("build_seconds")
            bsec_str = f"{float(bsec):.4f}" if isinstance(bsec, (int, float)) and not isinstance(bsec, bool) else ""

            manual_cnt = rec.get("manual_edit_count")
            manual_str = str(int(manual_cnt)) if isinstance(manual_cnt, int) and not isinstance(manual_cnt, bool) else "0" if rec else ""

            acc = rec.get("accuracy")
            acc_str = "" if acc is None else str(acc)
            mrr = rec.get("machine_review_rate")
            mrr_str = "" if mrr is None else str(mrr)

            writer.writerow(
                {
                    "rule_id": rid,
                    "rule_version": str(rec.get("rule_version") or "3.0"),
                    "build_status": str(rec.get("build_status") or rec.get("status") or "pending"),
                    "artifact_version": str(rec.get("artifact_version") or ""),
                    "artifact_sha256": str(rec.get("artifact_sha256") or ""),
                    "trace_path": str(rec.get("trace_path") or ""),
                    "shared_capabilities": caps_str,
                    "build_seconds": bsec_str,
                    "manual_edit_count": manual_str,
                    "accuracy": acc_str,
                    "machine_review_rate": mrr_str,
                }
            )


def seal_build_directory(
    build_dir: Path,
    compiled_records: list[dict[str, Any]],
    capabilities_dir: Path,
    runtime_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform two-phase self-reference-free sealing of BUILD_DIR.

    Phase 1: Clean junk, copy engine/capabilities & runtime_config.json (no secrets),
             hash each rule artifact file under engine/rules/, write artifact_manifest.json.
    Phase 2: Compute root_sha256 = path_digest(build_dir) after manifest is written.
    """
    bdir = Path(build_dir).resolve()
    bdir.mkdir(parents=True, exist_ok=True)
    clean_junk_and_verify_safe(bdir)

    # Copy capabilities source files and cap_registry.json into engine/capabilities/
    cap_src = Path(capabilities_dir).resolve()
    cap_dst = bdir / "engine" / "capabilities"
    cap_dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(cap_src.iterdir()):
        if item.is_symlink():
            raise ValueError(f"能力目录包含禁止的符号链接: {item}")
        if item.is_file() and (item.suffix == ".py" or item.name == "cap_registry.json"):
            shutil.copy2(item, cap_dst / item.name)

    # Write non-secret runtime_config.json
    safe_runtime_cfg = _strip_secrets(runtime_config or {})
    runtime_cfg_path = bdir / "engine" / "runtime_config.json"
    runtime_cfg_path.write_text(
        json.dumps(safe_runtime_cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    clean_junk_and_verify_safe(bdir)

    # Phase 1: Hash each rule artifact file (never root dir!) and write artifact_manifest.json
    entries: list[dict[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for rec in sorted(
        compiled_records,
        key=lambda r: (str(r["rule_id"]), str(r["rule_version"])),
    ):
        rid = str(rec["rule_id"])
        rver = str(rec["rule_version"])
        pair = (rid, rver)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        rel_path = f"engine/rules/{rid}@{rver}.json"
        art_file = bdir / rel_path
        if not art_file.is_file():
            raise FileNotFoundError(f"封存失败：缺少规则产物文件 {art_file}")
        file_sha = path_digest(art_file)
        entries.append(
            {
                "rule_id": rid,
                "rule_version": rver,
                "artifact_version": str(rec["artifact_version"]),
                "path": rel_path,
                "sha256": file_sha,
            }
        )

    manifest = {"entries": entries}
    manifest_path = bdir / "artifact_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    # Phase 2: Compute whole BUILD_DIR root digest after all files (including manifest) are written
    clean_junk_and_verify_safe(bdir)
    root_sha256 = path_digest(bdir)
    return {
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "root_sha256": root_sha256,
    }
