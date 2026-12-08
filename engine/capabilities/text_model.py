"""Text and model normalization capabilities (cap.text_norm@1.0.0, cap.model_norm@1.0.0).

Pure deterministic implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from engine.capabilities.registry import make_outcome, register_capability

_WILDCARD_RE = re.compile(r"[*?？＊]|系列|全部型号|全系列|通用型号|等型号|series", re.IGNORECASE)


@register_capability(
    cap_id="cap.text_norm",
    version="1.0.0",
    category="text",
    description="执行 Unicode NFKC 归一化并去除首尾空白，保留内部大小写、空格与标点",
    input_schema={"text": "string"},
    params_schema={},
)
def normalize_text(text: str) -> str:
    """Normalize text with Unicode NFKC and strip leading/trailing whitespace."""
    if not isinstance(text, str):
        raise TypeError("text 必须为字符串")
    return unicodedata.normalize("NFKC", text).strip()


def normalize_model(model: str) -> str:
    """Normalize model identifier per General Policy 3.0.

    - Applies Unicode NFKC + strip.
    - Uppercases ASCII Latin letters only.
    - Removes half-width spaces (' ') and half-width hyphens ('-').
    - NEVER equates 'O'/'0' or 'I'/'1'.
    """
    s = normalize_text(model)
    out_chars: list[str] = []
    for ch in s:
        if ch in (" ", "-"):
            continue
        if "a" <= ch <= "z":
            out_chars.append(ch.upper())
        else:
            out_chars.append(ch)
    return "".join(out_chars)


def _contains_wildcard(text: str) -> bool:
    return bool(_WILDCARD_RE.search(text))


@register_capability(
    cap_id="cap.model_norm",
    version="1.0.0",
    category="model",
    description="按总则型号规则归一化并比较实际型号与申报型号，严禁 O/0 与 I/1 等价，可选拦截通配符/系列简称",
    input_schema={
        "actual": "string | null",
        "declared": "string | null",
        "actual_unreadable": "optional bool",
    },
    params_schema={
        "reject_wildcard": "optional bool (default True)",
    },
)
def compare_model(
    actual: str | None,
    declared: str | None,
    reject_wildcard: bool = True,
    evidence: list[dict[str, Any]] | None = None,
    actual_unreadable: bool = False,
) -> dict[str, Any]:
    """Compare actual visible model against declared model."""
    cap_ref = "cap.model_norm@1.0.0"

    if actual_unreadable:
        return make_outcome(
            status="ambiguous",
            reason_code="actual_model_unreadable",
            reason="材料中的型号字段不可读，证据不足以确认是否一致",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if actual is None or not isinstance(actual, str) or not normalize_text(actual):
        return make_outcome(
            status="reject",
            reason_code="actual_model_missing",
            reason="完整检查范围内未见有效型号字段",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if declared is None or not isinstance(declared, str) or not normalize_text(declared):
        return make_outcome(
            status="ambiguous",
            reason_code="declared_model_missing",
            reason="申报型号缺失或为空，无法执行型号比对",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    actual_norm_text = normalize_text(actual)
    declared_norm_text = normalize_text(declared)

    if reject_wildcard and _contains_wildcard(actual_norm_text):
        return make_outcome(
            status="reject",
            reason_code="model_wildcard_rejected",
            reason=f"实际型号 '{actual_norm_text}' 包含通配符或系列简称，不符合完整型号要求",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    norm_actual = normalize_model(actual_norm_text)
    norm_declared = normalize_model(declared_norm_text)

    if norm_actual == norm_declared:
        return make_outcome(
            status="pass",
            reason_code="model_matched",
            reason=f"型号归一化一致：{actual_norm_text} == {declared_norm_text} (归一化值: {norm_actual})",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    return make_outcome(
        status="reject",
        reason_code="model_mismatch",
        reason=f"型号不一致：实际 '{actual_norm_text}' ({norm_actual}) != 申报 '{declared_norm_text}' ({norm_declared})",
        capability_ref=cap_ref,
        evidence=evidence,
    )
