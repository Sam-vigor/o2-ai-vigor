"""M1: entrance gatekeeper and read-only baseline lock (L1).

Pure deterministic. Validates the request, the feedback packet (feedback.schema.json 1.3.1), and
freezes the baseline by its official whole-directory SHA256.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from engine.official import contracts
from engine.official.artifact_hash import path_digest
from iterate.iterate_contracts import (
    SCHEMA_VERSION,
    BaselineHashMismatchError,
    BaselineLockSnapshot,
    CandidateDirExistsError,
    FeedbackItem,
    FeedbackPacket,
    FeedbackSchemaError,
    IterateRequest,
    ProtectedDataAccessError,
    FORBIDDEN_PATH_TOKENS,
)

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_TOP_KEYS = {"schema_version", "feedback_id", "base_artifact_sha256", "items"}
_ITEM_KEYS = {"packet_id", "audit_unit_id", "teacher_proposal", "teacher_source"}
_TAIL_PARTS = 3  # only the last N path components are screened (organizer mount roots are not ours)


def _path_hits_forbidden(path: Path) -> str | None:
    resolved = Path(path).resolve()
    parts = [p.lower() for p in resolved.parts if p not in ("\\", "/")]
    tail_dirs = parts[-4:-1] if len(parts) > 1 else []
    for dpart in tail_dirs:
        if dpart in ("references", "protected", "protected_set", "regression_set", "gold"):
            return dpart
        if dpart.startswith("regression_"):
            return "regression"

    fname = resolved.name.lower()
    stem = resolved.stem.lower()
    if any(
        stem.startswith(pref)
        for pref in ("references", "protected", "regression_set", "final_eval", "final_test")
    ) or fname == "gold.jsonl" or re.search(r"(?:^|[_-])gold(?:$|[_-])", stem):
        for token in FORBIDDEN_PATH_TOKENS:
            if token in fname:
                return token
        return fname
    return None


def validate_iterate_request(req: IterateRequest) -> None:
    """Fail fast on missing inputs, an already-existing candidate dir, or forbidden label paths."""
    base = Path(req.base_dir)
    if base.is_symlink() or not base.is_dir():
        raise BaselineHashMismatchError(f"--base 不是有效的基线目录: {base}", path=str(base))
    for label, p in (("--feedback", req.feedback_path), ("--input", req.input_path)):
        pp = Path(p)
        if not pp.is_file():
            raise FeedbackSchemaError(f"{label} 文件不存在: {pp}", path=str(pp))

    out = Path(req.out_dir)
    if out.exists() or out.is_symlink():
        raise CandidateDirExistsError(f"--out 候选目录必须尚不存在: {out}", path=str(out))
    base_r, out_r = base.resolve(), out.resolve()
    if out_r == base_r or base_r in out_r.parents or out_r in base_r.parents:
        raise CandidateDirExistsError("--out 不得与 --base 相同或互相嵌套", base=str(base_r), out=str(out_r))

    for label, p in (("--base", base), ("--feedback", req.feedback_path), ("--input", req.input_path)):
        hit = _path_hits_forbidden(Path(p))
        if hit:
            raise ProtectedDataAccessError(
                f"{label} 路径命中受保护数据禁区关键词 {hit!r}: {p}", path=str(p), token=hit
            )


def load_and_validate_feedback(feedback_path: Path) -> FeedbackPacket:
    """Strictly validate FEEDBACK_JSON against feedback.schema.json (additionalProperties=false)."""
    try:
        raw = contracts.regular_bytes(Path(feedback_path)).decode("utf-8")
        data = contracts.strict_loads(raw)
    except (contracts.ContractError, UnicodeDecodeError, OSError) as exc:
        raise FeedbackSchemaError(f"FEEDBACK_JSON 读取或解析失败: {exc}") from exc

    if not isinstance(data, dict) or set(data) != _TOP_KEYS:
        raise FeedbackSchemaError(
            "FEEDBACK_JSON 顶层字段必须恰好为 schema_version/feedback_id/base_artifact_sha256/items",
            got=sorted(data) if isinstance(data, dict) else type(data).__name__,
        )
    if data["schema_version"] != SCHEMA_VERSION:
        raise FeedbackSchemaError(f"schema_version 必须为 {SCHEMA_VERSION!r}", got=data["schema_version"])
    if not isinstance(data["feedback_id"], str) or not data["feedback_id"]:
        raise FeedbackSchemaError("feedback_id 必须为非空字符串")
    sha = data["base_artifact_sha256"]
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise FeedbackSchemaError("base_artifact_sha256 必须为 64 位小写十六进制")
    if not isinstance(data["items"], list):
        raise FeedbackSchemaError("items 必须为数组")

    items: list[FeedbackItem] = []
    seen: set[str] = set()
    for idx, it in enumerate(data["items"]):
        if not isinstance(it, dict) or set(it) != _ITEM_KEYS:
            raise FeedbackSchemaError(f"items[{idx}] 字段必须恰好为 {sorted(_ITEM_KEYS)}")
        for k in _ITEM_KEYS:
            if not isinstance(it[k], str) or not it[k].strip():
                raise FeedbackSchemaError(f"items[{idx}].{k} 必须为非空字符串")
        if it["packet_id"] in seen:
            raise FeedbackSchemaError(f"packet_id 重复: {it['packet_id']!r}")
        seen.add(it["packet_id"])
        items.append(FeedbackItem(**{k: it[k] for k in _ITEM_KEYS}))
    return FeedbackPacket(SCHEMA_VERSION, data["feedback_id"], sha, items)


def lock_baseline_snapshot(base_dir: Path, expected_sha256: str) -> BaselineLockSnapshot:
    """Freeze the baseline: recompute the official root digest and index every compiled rule."""
    base = Path(base_dir).resolve()
    actual = path_digest(base)
    if actual != expected_sha256:
        raise BaselineHashMismatchError(
            "反馈绑定的 base_artifact_sha256 与 --base 实际根目录摘要不一致",
            expected=expected_sha256,
            actual=actual,
        )
    try:
        manifest = json.loads((base / "artifact_manifest.json").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise BaselineHashMismatchError(f"基线缺少或损坏 artifact_manifest.json: {exc}") from exc

    rule_index: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("entries", []):
        key = f"{entry['rule_id']}@{entry['rule_version']}"
        rule_file = base / entry["path"]
        try:
            compiled = json.loads(rule_file.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise BaselineHashMismatchError(f"基线规则产物无法读取: {entry['path']}: {exc}") from exc
        rule_index[key] = {"entry": entry, "compiled": compiled}
    return BaselineLockSnapshot(base, actual, manifest, rule_index)


def assert_baseline_unmodified(snapshot: BaselineLockSnapshot) -> None:
    """Closing proof that BUILD_DIR stayed byte-identical for the whole run."""
    now = path_digest(snapshot.base_dir)
    if now != snapshot.base_artifact_sha256:
        raise BaselineHashMismatchError(
            "基线目录在 iterate 过程中被修改（违反只读红线）",
            before=snapshot.base_artifact_sha256,
            after=now,
        )
