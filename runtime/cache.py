"""Module 1: Version-isolated inference & perception cache (B-BUILD-03).

Cache keys strictly bind (rule_id, rule_version, artifact_sha256, meta_digest,
materials_digest) so B001 3.0 and 3.1 or minor material edits NEVER share cache.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any


class VersionedCache:
    """In-memory + optional disk cache strictly isolated by versioned cache_key."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self._mem: dict[str, dict[str, Any]] = {}
        self._cache_dir = Path(cache_dir).resolve() if cache_dir is not None else None
        if self._cache_dir is not None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._hits = 0
        self._misses = 0

    def _disk_path(self, cache_key: str) -> Path | None:
        if self._cache_dir is None:
            return None
        key_hash = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
        return self._cache_dir / f"{key_hash}.json"

    def get(self, cache_key: str) -> dict[str, Any] | None:
        """Retrieve a deep copy of cached payload for exact cache_key, or None."""
        if not isinstance(cache_key, str) or not cache_key.strip():
            self._misses += 1
            return None

        if cache_key in self._mem:
            self._hits += 1
            return copy.deepcopy(self._mem[cache_key])

        disk_file = self._disk_path(cache_key)
        if disk_file is not None and disk_file.is_file():
            try:
                wrapper = json.loads(disk_file.read_text(encoding="utf-8"))
                if wrapper.get("cache_key") == cache_key and isinstance(wrapper.get("payload"), dict):
                    self._mem[cache_key] = wrapper["payload"]
                    self._hits += 1
                    return copy.deepcopy(wrapper["payload"])
            except Exception:
                pass

        self._misses += 1
        return None

    def set(self, cache_key: str, payload: dict[str, Any]) -> None:
        """Store payload under exact cache_key (deep copied to prevent mutation)."""
        if not isinstance(cache_key, str) or not cache_key.strip():
            raise ValueError("cache_key 必须为非空字符串")
        if not isinstance(payload, dict):
            raise TypeError("cache payload 必须为 dict")

        stored = copy.deepcopy(payload)
        self._mem[cache_key] = stored

        disk_file = self._disk_path(cache_key)
        if disk_file is not None:
            tmp = disk_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {"cache_key": cache_key, "payload": stored},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            tmp.replace(disk_file)

    def stats(self) -> dict[str, int]:
        return {
            "hits": self._hits,
            "misses": self._misses,
            "size": len(self._mem),
        }
