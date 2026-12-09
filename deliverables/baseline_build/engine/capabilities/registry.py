"""Capability registry for versioned deterministic atomic capabilities.

Zero hardcoded rule_id policy: all capabilities operate strictly on generic
inputs and explicit params, and are resolved by exact (cap_id, version).
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from engine.official.artifact_hash import path_digest


@dataclass(frozen=True)
class CapabilityEntry:
    cap_id: str
    version: str
    category: str
    description: str
    input_schema: dict[str, Any]
    params_schema: dict[str, Any]
    func: Callable[..., Any]
    source_file: Path


_REGISTRY: dict[tuple[str, str], CapabilityEntry] = {}


def make_outcome(
    status: str,
    reason_code: str,
    reason: str,
    capability_ref: str,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a uniform CheckOutcome dict."""
    if status not in {"pass", "reject", "ambiguous"}:
        raise ValueError(f"Invalid CheckOutcome status: {status!r}")
    if not isinstance(reason_code, str) or not reason_code.strip():
        raise ValueError("reason_code must be a non-empty string")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")
    return {
        "status": status,
        "reason_code": reason_code.strip(),
        "reason": reason.strip(),
        "evidence": list(evidence) if evidence else [],
        "capability_ref": capability_ref,
    }


def register_capability(
    cap_id: str,
    version: str,
    category: str,
    description: str,
    input_schema: dict[str, Any],
    params_schema: dict[str, Any],
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator to register a deterministic capability into the global registry."""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        key = (cap_id, version)
        src_path = Path(inspect.getsourcefile(func) or inspect.getfile(func)).resolve()
        entry = CapabilityEntry(
            cap_id=cap_id,
            version=version,
            category=category,
            description=description,
            input_schema=input_schema,
            params_schema=params_schema,
            func=func,
            source_file=src_path,
        )
        _REGISTRY[key] = entry
        return func

    return decorator


def load_all_capabilities() -> None:
    """Import all built-in capability modules so their decorators execute."""
    from engine.capabilities import (  # noqa: F401
        applicability,
        carrier_spatial,
        cross_source,
        date_ops,
        evidence,
        format_phrase,
        text_model,
        unit_numeric,
    )


def resolve_capability(cap_id: str, version: str) -> Callable[..., Any]:
    """Resolve an exact (cap_id, version) capability callable. Raises KeyError if missing."""
    load_all_capabilities()
    key = (cap_id, version)
    if key not in _REGISTRY:
        raise KeyError(f"Capability not found: {cap_id}@{version}")
    return _REGISTRY[key].func


def get_capability_entry(cap_id: str, version: str) -> CapabilityEntry:
    """Return full CapabilityEntry metadata for (cap_id, version)."""
    load_all_capabilities()
    key = (cap_id, version)
    if key not in _REGISTRY:
        raise KeyError(f"Capability not found: {cap_id}@{version}")
    return _REGISTRY[key]


def export_capability_catalog(
    capabilities_dir: Path,
    out_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Enumerate all registered capabilities, hash each source .py via official
    artifact_hash.path_digest, and return deterministic CapabilityCard list.
    """
    load_all_capabilities()
    cap_dir = Path(capabilities_dir).resolve()
    cards: list[dict[str, Any]] = []

    for (cap_id, version) in sorted(_REGISTRY.keys()):
        entry = _REGISTRY[(cap_id, version)]
        # Prefer file inside capabilities_dir if matching basename exists, else entry.source_file
        candidate = cap_dir / entry.source_file.name
        target_file = candidate if candidate.is_file() else entry.source_file
        code_sha256 = path_digest(target_file)
        cards.append(
            {
                "cap_id": entry.cap_id,
                "version": entry.version,
                "category": entry.category,
                "description": entry.description,
                "input_schema": entry.input_schema,
                "params_schema": entry.params_schema,
                "source_file": target_file.name,
                "code_sha256": code_sha256,
            }
        )

    if out_path is not None:
        out_file = Path(out_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(
            json.dumps(cards, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    return cards
