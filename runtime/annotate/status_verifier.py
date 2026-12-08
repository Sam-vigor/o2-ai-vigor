"""Module 4: Deterministic text normalization & isolated single-target status verification.

Pure deterministic Python with zero rule_id hardcoding.
Enforces:
  1. unreadable -> value=None & status="unreadable"
  2. NFKC + strip + clean spaces around ONLY the first field-separator colon (protecting https://, case, hyphens)
  3. Isolated single-target format/domain validation via build's shared capability toolbox
     (NEVER contaminated by other fields on the same image or global_label == "reject").
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable

from engine.capabilities.date_ops import parse_strict_date

# Matches the first colon that is NOT part of a URL scheme like http:// or https://
_FIRST_FIELD_COLON_RE = re.compile(r"\s*:(?!//)\s*")
_DATE_RANGE_SPLIT_RE = re.compile(r"\s*(?:~|至|到|\bto\b)\s*", re.IGNORECASE)


def normalize_annotation_value(
    raw_value: str | None,
    target_row: dict[str, Any],
    visual_readability: str,
    target_kind: str,
) -> str | None:
    """Normalize transcribed value according to unicode_nfkc_strip while strictly preserving case & hyphens."""
    if visual_readability == "unreadable" or raw_value is None:
        return None

    s = unicodedata.normalize("NFKC", str(raw_value)).strip()
    if not s:
        return None

    target_desc = str(target_row.get("target", ""))

    if target_kind == "matrix_cell" or ("图例" in target_desc and ("有记录" in target_desc or "无记录" in target_desc)):
        cleaned = s.strip("[]【】\"'“” ")
        if "有记录" in cleaned:
            return "有记录"
        if "无记录" in cleaned:
            return "无记录"
        return cleaned

    is_full_field_line = (
        target_kind == "full_field_line"
        or "包含字段名" in target_desc
        or "完整文本行" in target_desc
    )
    if is_full_field_line and _FIRST_FIELD_COLON_RE.search(s):
        # Clean whitespace around ONLY the first field-separator colon; preserve https://, case, and hyphens
        s = _FIRST_FIELD_COLON_RE.sub(":", s, count=1)

    return s


def _split_field_name_and_val(value: str) -> tuple[str, str]:
    """Split '字段名:字段值' on the first non-URL colon; returns ('', value) if no field prefix."""
    m = _FIRST_FIELD_COLON_RE.search(value)
    if not m:
        return "", value.strip()
    return value[: m.start()].strip(), value[m.end() :].strip()


def _check_pattern(
    capability_resolver: Callable[[str, str], Callable[..., dict[str, Any]]],
    raw: str,
    pattern: str,
    require_exact_case: bool = True,
    date_prefix_fmt: str | None = None,
) -> bool:
    fn = capability_resolver("cap.pattern_format", "1.0.0")
    res = fn(
        raw=raw,
        pattern=pattern,
        require_exact_case=require_exact_case,
        date_prefix_fmt=date_prefix_fmt,
    )
    return res.get("status") == "pass"


def _validate_date_or_range(val: str) -> bool:
    """Return True if val is a valid Gregorian date (YYYY-MM-DD) or valid date range (start <= end)."""
    parts = [p.strip() for p in _DATE_RANGE_SPLIT_RE.split(val) if p.strip()]
    if len(parts) == 1:
        return parse_strict_date(parts[0], fmt="%Y-%m-%d") is not None
    if len(parts) == 2:
        d1 = parse_strict_date(parts[0], fmt="%Y-%m-%d")
        d2 = parse_strict_date(parts[1], fmt="%Y-%m-%d")
        return d1 is not None and d2 is not None and d1 <= d2
    return False


def _find_rule_pattern_for_field(
    compiled_rule: dict[str, Any],
    field_hint: str,
) -> tuple[str, bool, str | None] | None:
    """Inspect compiled_rule's cap.pattern_format steps for a matching field format constraint."""
    if not isinstance(compiled_rule, dict) or not field_hint:
        return None
    for step in compiled_rule.get("sop_steps") or []:
        if not isinstance(step, dict):
            continue
        if step.get("capability_ref") != "cap.pattern_format@1.0.0":
            continue
        params = step.get("params") or {}
        pattern = params.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            continue
        step_desc = f"{step.get('step_id', '')} {step.get('description', '')} {step.get('input_binding', '')}"
        if field_hint in step_desc:
            return (
                pattern,
                bool(params.get("require_exact_case", True)),
                params.get("date_prefix_fmt"),
            )
    return None


def verify_target_status(
    value: str | None,
    visual_readability: str,
    target_row: dict[str, Any],
    compiled_rule: dict[str, Any],
    capability_resolver: Callable[[str, str], Callable[..., dict[str, Any]]],
) -> str:
    """Deterministically classify target status into 'value' | 'unreadable' | 'invalid_value'.

    STRICT SINGLE-TARGET ISOLATION:
    Only checks whether THIS target's own value violates an explicit format or domain rule.
    NEVER uses global_label or other fields on the same image.
    """
    if visual_readability == "unreadable" or value is None:
        return "unreadable"

    target_desc = str(target_row.get("target", ""))
    field_name, field_val = _split_field_name_and_val(value)
    hint = f"{field_name} {target_desc}"

    # 1. Matrix cell legend domain check
    if "图例" in target_desc and ("有记录" in target_desc or "无记录" in target_desc):
        return "value" if value in ("有记录", "无记录") else "invalid_value"

    # 2. Material ID (材料编号): QLAB-6 digits
    if "材料编号" in hint:
        ok = _check_pattern(capability_resolver, field_val, r"^QLAB-\d{6}$", require_exact_case=True)
        return "value" if ok else "invalid_value"

    # 3. Batch / Lot number (批次号 / 批号): YYYYMMDD-NNN with strict Gregorian date prefix
    if "批次号" in hint or "批号" in hint:
        ok = _check_pattern(
            capability_resolver,
            field_val,
            r"^\d{8}-\d{3}$",
            require_exact_case=True,
            date_prefix_fmt="%Y%m%d",
        )
        return "value" if ok else "invalid_value"

    # 4. Support URL (支持地址 / 网址 / 链接): https:// + valid hostname
    if any(k in hint for k in ("支持地址", "网址", "官方地址", "服务地址")):
        ok = _check_pattern(
            capability_resolver,
            field_val,
            r"^https://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/[^\s]*)?$",
            require_exact_case=False,
        )
        return "value" if ok else "invalid_value"

    # 5. Carton piece count (整件数 / 箱内件数): positive integer + "件"
    if any(k in hint for k in ("整件数", "箱内件数")):
        ok = _check_pattern(capability_resolver, field_val, r"^[1-9]\d*件$", require_exact_case=True)
        return "value" if ok else "invalid_value"

    # 6. Strict Gregorian calendar date fields
    if any(k in hint for k in ("日期", "签发日", "生效日", "截止日", "有效期", "撤回日")):
        return "value" if _validate_date_or_range(field_val) else "invalid_value"

    # 7. Dynamic fallback to any matching cap.pattern_format step in compiled_rule
    if field_name:
        rule_pat = _find_rule_pattern_for_field(compiled_rule, field_name)
        if rule_pat is not None:
            pat, exact_case, date_fmt = rule_pat
            ok = _check_pattern(
                capability_resolver,
                field_val,
                pat,
                require_exact_case=exact_case,
                date_prefix_fmt=date_fmt,
            )
            return "value" if ok else "invalid_value"

    return "value"
