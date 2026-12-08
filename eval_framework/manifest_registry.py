"""Module 1: Declarative plugin manifest registry & enable/disable dispatcher.

Pure deterministic Python. Adding, removing, or toggling plugins only modifies
`plugins_manifest.json` without changing any host code (L-STRUCT-01, L-FUNC-15).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from engine.official import contracts

DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parent / "plugins_manifest.json"


def _is_valid_entrypoint(ep: Any) -> bool:
    if not isinstance(ep, str) or ":" not in ep:
        return False
    mod, func = ep.split(":", 1)
    return bool(mod.strip()) and bool(func.strip()) and ":" not in func


def load_plugin_manifest(manifest_path: Path = DEFAULT_MANIFEST_PATH) -> list[dict[str, Any]]:
    """Load and strictly validate plugins_manifest.json entries."""
    p = Path(manifest_path)
    raw = contracts.regular_bytes(p).decode("utf-8")
    data = contracts.strict_loads(raw)
    if not isinstance(data, list):
        raise contracts.ContractError("plugins_manifest.json 必须为 JSON 数组")

    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise contracts.ContractError(f"manifest[{idx}] 必须为对象")
        pid = item.get("plugin_id")
        pver = item.get("plugin_version")
        sver = item.get("input_schema_version")
        ep = item.get("entrypoint")
        enabled = item.get("enabled")
        timeout_sec = item.get("timeout_seconds")

        if not contracts.nonempty(pid, 256):
            raise contracts.ContractError(f"manifest[{idx}] 缺少非空 plugin_id")
        if pid in seen_ids:
            raise contracts.ContractError(f"manifest 存在重复 plugin_id: {pid}")
        seen_ids.add(pid)

        if not contracts.nonempty(pver, 128) or not contracts.nonempty(sver, 64):
            raise contracts.ContractError(f"manifest[{pid}] 缺少 plugin_version 或 input_schema_version")
        if not _is_valid_entrypoint(ep):
            raise contracts.ContractError(f"manifest[{pid}] entrypoint 必须为 module:func 格式: {ep!r}")
        if not isinstance(enabled, bool):
            raise contracts.ContractError(f"manifest[{pid}] enabled 必须为布尔值")
        if timeout_sec is not None:
            if type(timeout_sec) not in (int, float) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
                raise contracts.ContractError(f"manifest[{pid}] timeout_seconds 必须为正有限数或 null")

        entries.append(dict(item))
    return entries


def resolve_plugin_entry(plugin_spec: str, manifest_entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve plugin_spec by manifest plugin_id first, then module:func entrypoint fallback."""
    if not isinstance(plugin_spec, str) or not plugin_spec.strip():
        return None
    spec = plugin_spec.strip()
    for entry in manifest_entries:
        if entry.get("plugin_id") == spec:
            return dict(entry)

    if _is_valid_entrypoint(spec):
        return {
            "plugin_id": spec,
            "plugin_version": "external",
            "input_schema_version": "1.3.1",
            "entrypoint": spec,
            "enabled": True,
            "timeout_seconds": None,
            "description": "Direct module:function entrypoint",
        }
    return None


def select_enabled_plugins(
    manifest_entries: list[dict[str, Any]],
    requested_ids: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split manifest entries into (to_run, skipped_disabled). Disabled plugins get 0 calls."""
    req_set = set(requested_ids) if requested_ids is not None else None
    to_run: list[dict[str, Any]] = []
    skipped_disabled: list[dict[str, Any]] = []
    for entry in manifest_entries:
        if req_set is not None and entry["plugin_id"] not in req_set:
            continue
        if entry.get("enabled", True):
            to_run.append(dict(entry))
        else:
            skipped_disabled.append(dict(entry))
    return to_run, skipped_disabled
