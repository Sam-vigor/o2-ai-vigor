"""Regex format and fixed phrase capabilities (cap.pattern_format@1.0.0, cap.fixed_phrase@1.0.0).

Pure deterministic implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

import re
from typing import Any

from engine.capabilities.date_ops import parse_strict_date
from engine.capabilities.registry import make_outcome, register_capability
from engine.capabilities.text_model import normalize_text


@register_capability(
    cap_id="cap.pattern_format",
    version="1.0.0",
    category="format",
    description="先执行 NFKC+strip，再按正则与可选严格公历日期前缀校验字段格式",
    input_schema={"raw": "string | null"},
    params_schema={
        "pattern": "regex string",
        "require_exact_case": "optional bool (default True)",
        "date_prefix_fmt": "optional string (e.g. %Y%m%d or %Y-%m-%d)",
    },
)
def check_regex_format(
    raw: str | None,
    pattern: str,
    require_exact_case: bool = True,
    date_prefix_fmt: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate string format against regex and optional calendar date prefix."""
    cap_ref = "cap.pattern_format@1.0.0"

    if raw is None or not isinstance(raw, str) or not normalize_text(raw):
        return make_outcome(
            status="reject",
            reason_code="format_field_missing",
            reason="待校验字段为空或缺失",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    cleaned = normalize_text(raw)
    flags = 0 if require_exact_case else re.IGNORECASE
    if not re.fullmatch(pattern, cleaned, flags=flags):
        return make_outcome(
            status="reject",
            reason_code="format_pattern_mismatch",
            reason=f"字段值 '{cleaned}' 不符合格式要求 '{pattern}'",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if date_prefix_fmt:
        prefix_len = 8 if date_prefix_fmt == "%Y%m%d" else 10 if date_prefix_fmt == "%Y-%m-%d" else None
        prefix = cleaned[:prefix_len] if prefix_len else cleaned
        if parse_strict_date(prefix, fmt=date_prefix_fmt) is None:
            return make_outcome(
                status="reject",
                reason_code="format_date_prefix_invalid",
                reason=f"字段值 '{cleaned}' 的日期前缀 '{prefix}' 不是合法公历日期",
                capability_ref=cap_ref,
                evidence=evidence,
            )

    return make_outcome(
        status="pass",
        reason_code="format_pattern_ok",
        reason=f"字段值 '{cleaned}' 符合格式要求",
        capability_ref=cap_ref,
        evidence=evidence,
    )


def _prep_phrase_text(text: str, allow_line_break: bool, case_sensitive: bool) -> str:
    s = normalize_text(text)
    if allow_line_break:
        s = s.replace("\r", "").replace("\n", "")
    if not case_sensitive:
        s = s.lower()
    return s


@register_capability(
    cap_id="cap.fixed_phrase",
    version="1.0.0",
    category="phrase",
    description="固定警示文案、互斥文案冲突与有序步骤校验，不做未授权同义词扩展",
    input_schema={"texts": "list[string]"},
    params_schema={
        "required": "optional list[string]",
        "forbidden_pairs": "optional list[tuple[string, string]]",
        "ordered_steps": "optional list[string]",
        "allow_line_break": "optional bool (default False)",
        "case_sensitive": "optional bool (default True)",
    },
)
def check_fixed_phrases(
    texts: list[str],
    required: list[str] | None = None,
    forbidden_pairs: list[tuple[str, str]] | None = None,
    ordered_steps: list[str] | None = None,
    allow_line_break: bool = False,
    case_sensitive: bool = True,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate required fixed phrases, mutually exclusive pairs, and strict step ordering."""
    cap_ref = "cap.fixed_phrase@1.0.0"

    prepared_list = [
        _prep_phrase_text(t, allow_line_break=allow_line_break, case_sensitive=case_sensitive)
        for t in texts
        if isinstance(t, str)
    ]
    joined = "\n".join(prepared_list)

    if forbidden_pairs:
        for a, b in forbidden_pairs:
            pa = _prep_phrase_text(a, allow_line_break=allow_line_break, case_sensitive=case_sensitive)
            pb = _prep_phrase_text(b, allow_line_break=allow_line_break, case_sensitive=case_sensitive)
            if pa in joined and pb in joined:
                return make_outcome(
                    status="reject",
                    reason_code="forbidden_phrase_conflict",
                    reason=f"同时出现互斥文案: '{a}' 与 '{b}'",
                    capability_ref=cap_ref,
                    evidence=evidence,
                )

    if required:
        missing = []
        for phrase in required:
            pp = _prep_phrase_text(phrase, allow_line_break=allow_line_break, case_sensitive=case_sensitive)
            if pp not in joined:
                missing.append(phrase)
        if missing:
            return make_outcome(
                status="reject",
                reason_code="required_phrase_missing",
                reason=f"缺少规定固定文案: {missing}",
                capability_ref=cap_ref,
                evidence=evidence,
            )

    if ordered_steps:
        last_pos = -1
        for step in ordered_steps:
            ps = _prep_phrase_text(step, allow_line_break=allow_line_break, case_sensitive=case_sensitive)
            count = joined.count(ps)
            if count == 0:
                return make_outcome(
                    status="reject",
                    reason_code="ordered_step_missing",
                    reason=f"缺少规定步骤文案: '{step}'",
                    capability_ref=cap_ref,
                    evidence=evidence,
                )
            if count > 1:
                return make_outcome(
                    status="reject",
                    reason_code="ordered_step_duplicated",
                    reason=f"步骤文案重复出现 {count} 次: '{step}'",
                    capability_ref=cap_ref,
                    evidence=evidence,
                )
            pos = joined.find(ps)
            if pos <= last_pos:
                return make_outcome(
                    status="reject",
                    reason_code="ordered_step_out_of_order",
                    reason=f"步骤文案顺序错误: '{step}'",
                    capability_ref=cap_ref,
                    evidence=evidence,
                )
            last_pos = pos

    return make_outcome(
        status="pass",
        reason_code="fixed_phrases_ok",
        reason="固定文案、互斥关系及步骤顺序均满足要求",
        capability_ref=cap_ref,
        evidence=evidence,
    )
