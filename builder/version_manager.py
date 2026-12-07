"""Immutable multi-version release registry with integrity-verified activation & rollback.

Persists to an external version_registry.json (outside any sealed BUILD_DIR).
Never deletes or mutates historical release directories (B-BUILD-03/04, P-TASK-13/14).
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

from engine.official.artifact_hash import path_digest


class VersionRegistry:
    """Manages build releases, active version pointers, and integrity-checked rollbacks."""

    def __init__(self, registry_path: Path) -> None:
        self.registry_path = Path(registry_path).resolve()
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.registry_path.is_file():
            self._save(
                {
                    "schema_version": "1.0",
                    "active_version_id": None,
                    "active_build_dir": None,
                    "active_root_sha256": None,
                    "releases": {},
                    "history": [],
                }
            )

    def _load(self) -> dict[str, Any]:
        return json.loads(self.registry_path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.registry_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.registry_path)

    def _now_iso(self) -> str:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    def register_build_release(
        self,
        build_dir: Path,
        root_sha256: str,
        parent_sha256: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Verify build_dir root SHA256 and register an immutable release entry."""
        bdir = Path(build_dir).resolve()
        actual_sha = path_digest(bdir)
        if actual_sha != root_sha256:
            raise ValueError(
                f"构建目录摘要校验失败：期望 {root_sha256}，实际 {actual_sha}"
            )

        data = self._load()
        version_id = f"rel-{root_sha256[:12]}"
        if version_id in data["releases"]:
            return data["releases"][version_id]

        entry = {
            "version_id": version_id,
            "build_dir": str(bdir),
            "root_sha256": root_sha256,
            "parent_sha256": parent_sha256,
            "note": note,
            "created_at": self._now_iso(),
        }
        data["releases"][version_id] = entry
        data["history"].append(
            {
                "action": "register",
                "version_id": version_id,
                "root_sha256": root_sha256,
                "at": entry["created_at"],
            }
        )
        self._save(data)
        return entry

    def activate_version(self, version_id: str) -> dict[str, Any]:
        """Atomically activate a registered release after re-verifying directory SHA256."""
        data = self._load()
        entry = data["releases"].get(version_id)
        if entry is None:
            raise KeyError(f"未找到已注册发布版本: {version_id}")

        bdir = Path(entry["build_dir"])
        if not bdir.is_dir():
            raise FileNotFoundError(f"发布目录不存在: {bdir}")
        actual_sha = path_digest(bdir)
        if actual_sha != entry["root_sha256"]:
            raise ValueError(
                f"拒绝激活：目录 {bdir} 已被篡改（期望 {entry['root_sha256']}，实际 {actual_sha}）"
            )

        data["active_version_id"] = version_id
        data["active_build_dir"] = str(bdir)
        data["active_root_sha256"] = actual_sha
        data["history"].append(
            {
                "action": "activate",
                "version_id": version_id,
                "root_sha256": actual_sha,
                "at": self._now_iso(),
            }
        )
        self._save(data)
        return entry

    def rollback_to_version(self, target_version_id_or_sha: str) -> dict[str, Any]:
        """Restore active pointer to a previous release by version_id or root_sha256."""
        data = self._load()
        target_entry: dict[str, Any] | None = None

        if target_version_id_or_sha in data["releases"]:
            target_entry = data["releases"][target_version_id_or_sha]
        else:
            for entry in data["releases"].values():
                if entry["root_sha256"] == target_version_id_or_sha or entry[
                    "root_sha256"
                ].startswith(target_version_id_or_sha):
                    target_entry = entry
                    break

        if target_entry is None:
            raise KeyError(f"回滚失败：未找到目标版本或哈希 {target_version_id_or_sha!r}")

        bdir = Path(target_entry["build_dir"])
        actual_sha = path_digest(bdir)
        if actual_sha != target_entry["root_sha256"]:
            raise ValueError(
                f"回滚目标目录完整性校验失败（期望 {target_entry['root_sha256']}，实际 {actual_sha}）"
            )

        data["active_version_id"] = target_entry["version_id"]
        data["active_build_dir"] = str(bdir)
        data["active_root_sha256"] = actual_sha
        data["history"].append(
            {
                "action": "rollback",
                "version_id": target_entry["version_id"],
                "root_sha256": actual_sha,
                "at": self._now_iso(),
            }
        )
        self._save(data)
        return target_entry

    def get_active_release(self) -> dict[str, Any] | None:
        data = self._load()
        vid = data.get("active_version_id")
        if not vid:
            return None
        return data["releases"].get(vid)

    def list_releases(self) -> list[dict[str, Any]]:
        data = self._load()
        return list(data["releases"].values())
