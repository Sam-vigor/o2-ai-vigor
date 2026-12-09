"""Line-by-line isolated rule loader with duplicate-key & schema checks (Module 6).

Bad lines are isolated with 1-based line numbers into import_errors and NEVER
block valid rules (A-INCR-01, P-TASK-01/02/03).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from engine.official.artifact_hash import digest_obj


def _strict_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"重复 JSON 键: {k!r}")
        obj[k] = v
    return obj


def _strict_parse_constant(const: str) -> Any:
    raise ValueError(f"非法 JSON 数值常量: {const}")


def load_rules_with_isolation(
    rules_path: Path,
    general_text: str = "",
    supplement_text: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load RULES_JSONL line by line with fault isolation and (rule_id, version) deduplication.

    Returns:
        (valid_packets, import_errors)
    """
    path = Path(rules_path)
    if not path.is_file():
        raise FileNotFoundError(f"规则文件不存在: {path}")

    valid_packets: list[dict[str, Any]] = []
    import_errors: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    # Keep references to general/supplement hashes for optional auditing
    general_sha = digest_obj({"general": general_text}) if general_text else ""
    supplement_sha = digest_obj({"supplement": supplement_text}) if supplement_text else ""

    raw_lines = path.read_text(encoding="utf-8-sig").splitlines()
    for line_no, raw_line in enumerate(raw_lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        snippet = stripped[:160]

        try:
            obj = json.loads(
                stripped,
                object_pairs_hook=_strict_pairs_hook,
                parse_constant=_strict_parse_constant,
            )
        except Exception as exc:
            import_errors.append(
                {
                    "line_no": line_no,
                    "error_code": "invalid_json",
                    "reason": f"第 {line_no} 行 JSON 解析失败: {exc}",
                    "raw_snippet": snippet,
                }
            )
            continue

        if not isinstance(obj, dict):
            import_errors.append(
                {
                    "line_no": line_no,
                    "error_code": "non_object_record",
                    "reason": f"第 {line_no} 行不是 JSON 对象",
                    "raw_snippet": snippet,
                }
            )
            continue

        rule_id = obj.get("rule_id")
        rule_version = obj.get("version") if "version" in obj else obj.get("rule_version")
        rule_text = obj.get("rule_text")

        missing_fields = []
        if not isinstance(rule_id, str) or not rule_id.strip():
            missing_fields.append("rule_id")
        if not isinstance(rule_version, str) or not rule_version.strip():
            missing_fields.append("version")
        if not isinstance(rule_text, str) or not rule_text.strip():
            missing_fields.append("rule_text")

        if missing_fields:
            import_errors.append(
                {
                    "line_no": line_no,
                    "error_code": "missing_required_fields",
                    "reason": f"第 {line_no} 行缺少必填非空字段: {missing_fields}",
                    "raw_snippet": snippet,
                }
            )
            continue

        rid = rule_id.strip()
        rver = rule_version.strip()
        rtext = rule_text.strip()
        key = (rid, rver)

        if key in seen_keys:
            import_errors.append(
                {
                    "line_no": line_no,
                    "error_code": "duplicate_rule_version",
                    "reason": f"第 {line_no} 行重复定义规则 {rid}@{rver}，已忽略重复项保持唯一活动记录",
                    "raw_snippet": snippet,
                }
            )
            continue
        seen_keys.add(key)

        source_sha256 = digest_obj(
            {
                "rule_id": rid,
                "rule_version": rver,
                "rule_text": rtext,
            }
        )

        packet: dict[str, Any] = {
            "line_no": line_no,
            "rule_id": rid,
            "rule_version": rver,
            "version": rver,
            "title": str(obj.get("title", "")).strip(),
            "rule_text": rtext,
            "required_metadata": list(obj.get("required_metadata", []))
            if isinstance(obj.get("required_metadata"), list)
            else [],
            "material_role_candidates": list(obj.get("material_role_candidates", []))
            if isinstance(obj.get("material_role_candidates"), list)
            else [],
            "source_sha256": source_sha256,
            "general_sha256": general_sha,
            "supplement_sha256": supplement_sha,
        }
        if "rule_family_id" in obj:
            packet["rule_family_id"] = obj["rule_family_id"]
        if "rule_family" in obj:
            packet["rule_family"] = obj["rule_family"]

        valid_packets.append(packet)

    return valid_packets, import_errors
