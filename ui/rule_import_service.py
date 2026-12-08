"""L1 Rule Import & Fault-Isolated Parsing Service (PM2: P-TASK-01/02/03, P-UX-03 Scene 1).

Supports JSONL, JSON, CSV, and Markdown rule packages.
- Enforces (rule_id, rule_version) idempotent deduplication (P-TASK-02)
- Isolates malformed records with exact 1-based line numbers & error codes while preserving
  all valid records (P-TASK-03)
- Emits ActionableErrorCard(scene='rule_import_error') when errors occur (P-UX-03)
"""

from __future__ import annotations

import csv
import datetime
import io
import json
import re
import uuid
from pathlib import Path
from typing import Any

from engine.official.artifact_hash import digest_obj
from ui.schemas import (
    ActionableErrorCard,
    NextAction,
    RuleImportErrorRecord,
    RuleImportResponse,
)
from ui.state_store import StateStore


def _strict_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"重复 JSON 键: {k!r}")
        obj[k] = v
    return obj


def _strict_parse_constant(const: str) -> Any:
    raise ValueError(f"非法 JSON 数值常量: {const}")


def _validate_rule_obj(
    obj: dict[str, Any],
    line_no: int,
    source_file: str,
    batch_id: str,
    snippet: str,
    seen_keys: set[tuple[str, str]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    rid_raw = obj.get("rule_id")
    rver_raw = obj.get("version") if "version" in obj else obj.get("rule_version")
    rtext_raw = obj.get("rule_text")

    missing = []
    if not isinstance(rid_raw, str) or not rid_raw.strip():
        missing.append("rule_id")
    if not isinstance(rver_raw, str) or not rver_raw.strip():
        missing.append("version")
    if not isinstance(rtext_raw, str) or not rtext_raw.strip():
        missing.append("rule_text")

    if missing:
        rid_hint = str(rid_raw).strip() if isinstance(rid_raw, str) and rid_raw.strip() else f"line_{line_no}"
        return None, {
            "error_id": f"err-{uuid.uuid4().hex[:10]}",
            "batch_id": batch_id,
            "source_file": source_file,
            "line_no": line_no,
            "record_ref": f"{source_file} 第 {line_no} 行 ({rid_hint})",
            "error_code": "IMPORT_MISSING_FIELD",
            "reason": f"第 {line_no} 行缺少必填非空字段: {missing}",
            "raw_snippet": snippet[:200],
        }

    rid = rid_raw.strip()
    rver = rver_raw.strip()
    rtext = rtext_raw.strip()
    key = (rid, rver)
    if key in seen_keys:
        return None, {
            "error_id": f"err-{uuid.uuid4().hex[:10]}",
            "batch_id": batch_id,
            "source_file": source_file,
            "line_no": line_no,
            "record_ref": f"{source_file} 第 {line_no} 行 ({rid}@{rver})",
            "error_code": "IMPORT_DUPLICATE_KEY",
            "reason": f"第 {line_no} 行文件内重复定义规则 {rid}@{rver}，已忽略重复项保持唯一活动记录",
            "raw_snippet": snippet[:200],
        }
    seen_keys.add(key)

    title = str(obj.get("title") or rid).strip()
    rule_group = "base" if rid.upper().startswith("B") else "advanced"
    clean_obj = dict(obj)
    clean_obj["rule_id"] = rid
    clean_obj["version"] = rver
    clean_obj["rule_version"] = rver
    clean_obj["title"] = title
    clean_obj["rule_text"] = rtext
    src_sha = digest_obj({"rule_id": rid, "rule_version": rver, "rule_text": rtext})

    return {
        "rule_uid": f"{rid}@{rver}",
        "rule_id": rid,
        "rule_version": rver,
        "title": title,
        "rule_group": rule_group,
        "source_path": source_file,
        "source_sha256": src_sha,
        "raw_text": rtext,
        "raw_obj": clean_obj,
    }, None


def _parse_jsonl_text(
    text: str, source_file: str, batch_id: str, seen_keys: set[tuple[str, str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    valid: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    processed = 0
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        processed += 1
        snippet = stripped[:200]
        try:
            obj = json.loads(
                stripped,
                object_pairs_hook=_strict_pairs_hook,
                parse_constant=_strict_parse_constant,
            )
        except Exception as exc:
            errors.append(
                {
                    "error_id": f"err-{uuid.uuid4().hex[:10]}",
                    "batch_id": batch_id,
                    "source_file": source_file,
                    "line_no": line_no,
                    "record_ref": f"{source_file} 第 {line_no} 行",
                    "error_code": "IMPORT_MALFORMED_ROW",
                    "reason": f"第 {line_no} 行 JSON 解析失败: {exc}",
                    "raw_snippet": snippet,
                }
            )
            continue

        if not isinstance(obj, dict):
            errors.append(
                {
                    "error_id": f"err-{uuid.uuid4().hex[:10]}",
                    "batch_id": batch_id,
                    "source_file": source_file,
                    "line_no": line_no,
                    "record_ref": f"{source_file} 第 {line_no} 行",
                    "error_code": "IMPORT_MALFORMED_ROW",
                    "reason": f"第 {line_no} 行不是 JSON 对象",
                    "raw_snippet": snippet,
                }
            )
            continue

        rec, err = _validate_rule_obj(obj, line_no, source_file, batch_id, snippet, seen_keys)
        if rec is not None:
            valid.append(rec)
        if err is not None:
            errors.append(err)
    return valid, errors, processed


def _parse_csv_text(
    text: str, source_file: str, batch_id: str, seen_keys: set[tuple[str, str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    valid: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    processed = 0
    reader = csv.DictReader(io.StringIO(text))
    for row_idx, row in enumerate(reader, start=2):
        processed += 1
        snippet = json.dumps(row, ensure_ascii=False)[:200]
        if None in row:
            errors.append(
                {
                    "error_id": f"err-{uuid.uuid4().hex[:10]}",
                    "batch_id": batch_id,
                    "source_file": source_file,
                    "line_no": row_idx,
                    "record_ref": f"{source_file} 第 {row_idx} 行",
                    "error_code": "IMPORT_MALFORMED_ROW",
                    "reason": f"第 {row_idx} 行 CSV 列数与表头不匹配",
                    "raw_snippet": snippet,
                }
            )
            continue
        rec, err = _validate_rule_obj(row, row_idx, source_file, batch_id, snippet, seen_keys)
        if rec is not None:
            valid.append(rec)
        if err is not None:
            errors.append(err)
    return valid, errors, processed


def _parse_json_text(
    text: str, source_file: str, batch_id: str, seen_keys: set[tuple[str, str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    try:
        data = json.loads(text, parse_constant=_strict_parse_constant)
    except Exception as exc:
        return [], [
            {
                "error_id": f"err-{uuid.uuid4().hex[:10]}",
                "batch_id": batch_id,
                "source_file": source_file,
                "line_no": 1,
                "record_ref": f"{source_file} 第 1 行",
                "error_code": "IMPORT_MALFORMED_ROW",
                "reason": f"JSON 文件解析失败: {exc}",
                "raw_snippet": text[:200],
            }
        ], 1

    items = data if isinstance(data, list) else [data]
    valid: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            errors.append(
                {
                    "error_id": f"err-{uuid.uuid4().hex[:10]}",
                    "batch_id": batch_id,
                    "source_file": source_file,
                    "line_no": idx,
                    "record_ref": f"{source_file} 第 {idx} 条",
                    "error_code": "IMPORT_MALFORMED_ROW",
                    "reason": f"第 {idx} 条记录不是 JSON 对象",
                    "raw_snippet": str(item)[:200],
                }
            )
            continue
        rec, err = _validate_rule_obj(
            item, idx, source_file, batch_id, json.dumps(item, ensure_ascii=False)[:200], seen_keys
        )
        if rec is not None:
            valid.append(rec)
        if err is not None:
            errors.append(err)
    return valid, errors, len(items)


def _parse_markdown_text(
    text: str, source_file: str, batch_id: str, seen_keys: set[tuple[str, str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Parse Markdown rule headings such as `### R001@3.0 标题` or `## R001 标题`."""
    lines = text.splitlines()
    heading_re = re.compile(r"^#{1,4}\s+([BR]\d{3})(?:[@\s]+([0-9]+\.[0-9]+))?\s*(.*)$")
    sections: list[tuple[int, str, str, str, list[str]]] = []
    curr: tuple[int, str, str, str, list[str]] | None = None
    for idx, line in enumerate(lines, start=1):
        m = heading_re.match(line.strip())
        if m:
            if curr is not None:
                sections.append(curr)
            rid = m.group(1)
            rver = m.group(2) or "3.0"
            title = (m.group(3) or rid).strip()
            curr = (idx, rid, rver, title, [])
        elif curr is not None:
            curr[4].append(line)
    if curr is not None:
        sections.append(curr)

    valid: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line_no, rid, rver, title, body_lines in sections:
        body = "\n".join(body_lines).strip()
        obj = {"rule_id": rid, "version": rver, "title": title, "rule_text": body}
        rec, err = _validate_rule_obj(
            obj, line_no, source_file, batch_id, f"#{rid}@{rver} {title}"[:200], seen_keys
        )
        if rec is not None:
            valid.append(rec)
        if err is not None:
            errors.append(err)
    return valid, errors, len(sections)


def _parse_single_file(
    raw_bytes: bytes,
    filename: str,
    batch_id: str,
    seen_keys: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    suffix = Path(filename).suffix.lower()
    if suffix == ".jsonl":
        return _parse_jsonl_text(text, filename, batch_id, seen_keys)
    if suffix == ".csv":
        return _parse_csv_text(text, filename, batch_id, seen_keys)
    if suffix == ".json":
        return _parse_json_text(text, filename, batch_id, seen_keys)
    if suffix == ".md":
        return _parse_markdown_text(text, filename, batch_id, seen_keys)
    # Fallback: try jsonl
    return _parse_jsonl_text(text, filename, batch_id, seen_keys)


def _build_import_error_card(
    source_file: str,
    errors: list[dict[str, Any]],
    unique_active_count: int,
    batch_id: str,
) -> ActionableErrorCard:
    line_preview = ", ".join(str(e["line_no"]) for e in errors[:5])
    if len(errors) > 5:
        line_preview += f" 等共 {len(errors)} 行"
    first = errors[0]
    return ActionableErrorCard(
        scene="rule_import_error",
        failed_target=f"{source_file} 第 {line_preview} 行",
        error_code=str(first["error_code"]),
        reason=f"共检测到 {len(errors)} 条损坏记录（首条原因：{first['reason']}）；其余合法规则已隔离保留，可正常构建与审核。",
        next_actions=[
            NextAction(
                label=f"查看已入库合法规则 ({unique_active_count} 条)",
                action_type="view_valid_rules",
                payload={"batch_id": batch_id},
            ),
            NextAction(
                label="下载损坏行明细并修复后重新导入",
                action_type="download_import_errors",
                payload={"batch_id": batch_id},
            ),
        ],
    )


def import_rules_from_source(
    source_path_or_bytes: Path | bytes,
    filename: str,
    store: StateStore,
) -> RuleImportResponse:
    """Import rules from file path, directory path, or uploaded bytes with line isolation."""
    batch_id = f"imp-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    seen_keys: set[tuple[str, str]] = set()
    all_valid: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []
    total_processed = 0
    display_source = filename

    if isinstance(source_path_or_bytes, (bytes, bytearray)):
        v, e, p = _parse_single_file(bytes(source_path_or_bytes), filename, batch_id, seen_keys)
        all_valid.extend(v)
        all_errors.extend(e)
        total_processed += p
    else:
        path = Path(source_path_or_bytes)
        if not path.exists():
            raise FileNotFoundError(f"规则文件或目录不存在: {path}")
        if path.is_dir():
            display_source = str(path)
            files = sorted(path.glob("*.jsonl"))
            if not files:
                raise FileNotFoundError(f"目录下未找到 .jsonl 规则文件: {path}")
            for fp in files:
                v, e, p = _parse_single_file(
                    fp.read_bytes(), fp.name, batch_id, seen_keys
                )
                all_valid.extend(v)
                all_errors.extend(e)
                total_processed += p
        else:
            display_source = path.name
            v, e, p = _parse_single_file(path.read_bytes(), path.name, batch_id, seen_keys)
            all_valid.extend(v)
            all_errors.extend(e)
            total_processed += p

    if all_valid:
        store.upsert_rules_idempotent(all_valid, batch_id=batch_id)
    if all_errors:
        store.record_import_errors(all_errors)

    counts = store.count_rules_summary()
    err_records = [
        RuleImportErrorRecord(
            error_id=str(e["error_id"]),
            batch_id=str(e["batch_id"]),
            source_file=str(e["source_file"]),
            line_no=int(e["line_no"]),
            record_ref=str(e["record_ref"]),
            error_code=str(e["error_code"]),
            reason=str(e["reason"]),
            raw_snippet=str(e.get("raw_snippet") or ""),
            created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )
        for e in all_errors
    ]
    error_card = (
        _build_import_error_card(
            display_source,
            all_errors,
            counts["unique_active_count"],
            batch_id,
        )
        if all_errors
        else None
    )

    return RuleImportResponse(
        batch_id=batch_id,
        source_file=display_source,
        processed_count=total_processed,
        valid_count=len(all_valid),
        unique_active_count=counts["unique_active_count"],
        advanced_unique_count=counts["advanced_unique_count"],
        base_unique_count=counts["base_unique_count"],
        error_count=len(all_errors),
        errors=err_records,
        error_card=error_card,
    )


def list_rules(
    store: StateStore,
    group: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Query active persisted rules along with unique summary counts."""
    rules = store.list_rules(group=group, search=search)
    counts = store.count_rules_summary()
    return {
        "rules": rules,
        **counts,
    }


def get_rule_text(store: StateStore, rule_id: str, rule_version: str) -> dict[str, Any]:
    """Retrieve exact versioned rule source text and SHA256 (P-TASK-08, P-UX-02)."""
    row = store.get_rule(rule_id, rule_version)
    if row is None:
        raise KeyError(f"未找到指定版本规则: {rule_id}@{rule_version}")
    return {
        "rule_uid": row["rule_uid"],
        "rule_id": row["rule_id"],
        "rule_version": row["rule_version"],
        "title": row["title"],
        "rule_group": row["rule_group"],
        "raw_text": row["raw_text"],
        "source_sha256": row["source_sha256"],
        "source_path": row["source_path"],
        "updated_at": row["updated_at"],
    }
