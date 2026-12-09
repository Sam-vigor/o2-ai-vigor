"""Rule semantic gap clarification validator (Module 4: A-REUSE-03).

Validates conditional clarification branches for semantic-gap rules (e.g. peer
conflict without precedence, or undefined threshold) without hardcoding
external unauthorized thresholds or diffusing ambiguous across non-gap branches.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_VALID_GAP_TYPES = {"peer_conflict", "undefined_threshold"}
_PEER_CONFLICT_HINTS = ("同级要求", "未指定例外或优先级", "同级冲突")
_UNDEFINED_THRESHOLD_HINTS = ("未定义", "尺寸范围", "判别方法")


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def detect_expected_gap_type(rule_text: str) -> str | None:
    """Detect whether rule_text explicitly declares a semantic gap."""
    norm = _norm_ws(rule_text)
    if any(h in norm for h in _PEER_CONFLICT_HINTS):
        return "peer_conflict"
    if "未定义" in norm and ("尺寸范围" in norm or "判别方法" in norm or "阈值" in norm):
        return "undefined_threshold"
    return None


def _extract_numeric_values(obj: Any) -> list[int | float]:
    nums: list[int | float] = []
    if isinstance(obj, bool) or obj is None:
        return nums
    if isinstance(obj, (int, float)):
        nums.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            nums.extend(_extract_numeric_values(v))
    elif isinstance(obj, list):
        for item in obj:
            nums.extend(_extract_numeric_values(item))
    return nums


def _is_always_true_condition(cond: Any) -> bool:
    if not isinstance(cond, dict):
        return True
    op = cond.get("op")
    if op == "always_true":
        return True
    if op in ("AND", "OR"):
        children = cond.get("children", [])
        if not children:
            return True
        if op == "AND" and all(_is_always_true_condition(c) for c in children):
            return True
        if op == "OR" and any(_is_always_true_condition(c) for c in children):
            return True
    return False


def validate_clarification_branches(
    sop_payload: dict[str, Any],
    rule_packet: dict[str, Any],
) -> list[str]:
    """Validate clarification branches for semantic-gap rules and any declared clarifications."""
    errors: list[str] = []
    rule_text = str(rule_packet.get("rule_text", ""))
    norm_rule_text = _norm_ws(rule_text)
    expected_gap = detect_expected_gap_type(rule_text)

    clarifications = sop_payload.get("clarifications")
    if clarifications is None:
        clarifications = []
    if not isinstance(clarifications, list):
        return ["sop.clarifications 必须为列表"]

    if expected_gap is not None and len(clarifications) == 0:
        errors.append(
            f"规则原文存在语义缺口（{expected_gap}），sop.clarifications 不能为空，必须提供可运行的条件澄清分支"
        )
        return errors

    for idx, clr in enumerate(clarifications):
        prefix = f"sop.clarifications[{idx}]"
        if not isinstance(clr, dict):
            errors.append(f"{prefix} 必须为对象")
            continue

        cid = clr.get("clarification_id")
        if not isinstance(cid, str) or not cid.strip():
            errors.append(f"{prefix}.clarification_id 必须为非空字符串")

        gap_type = clr.get("gap_type")
        if gap_type not in _VALID_GAP_TYPES:
            errors.append(f"{prefix}.gap_type 必须为 {sorted(_VALID_GAP_TYPES)} 之一，实际为 {gap_type!r}")
        elif expected_gap is not None and gap_type != expected_gap:
            errors.append(f"{prefix}.gap_type 应为 '{expected_gap}'，实际为 '{gap_type}'")

        trigger = clr.get("trigger_condition")
        if not isinstance(trigger, dict) or not trigger:
            errors.append(f"{prefix}.trigger_condition 必须为非空条件对象")
        elif _is_always_true_condition(trigger):
            errors.append(
                f"{prefix}.trigger_condition 禁止使用 always_true 一刀切扩散为全规则 ambiguous"
            )
        elif isinstance(sop_payload.get("applicability"), dict) and trigger == sop_payload.get("applicability"):
            errors.append(
                f"{prefix}.trigger_condition 禁止与 sop.applicability 完全等价（否则所有适用样本都会被一刀切判为 ambiguous），必须收窄到真正命中语义缺口或冲突的具体子条件"
            )

        if clr.get("result_label") != "ambiguous":
            errors.append(f"{prefix}.result_label 必须固定为 'ambiguous'")

        if clr.get("execution_status") == "error":
            errors.append(f"{prefix} 严禁将语义缺口标记为 execution_status=error")

        if not isinstance(clr.get("reason_code"), str) or not clr["reason_code"].strip():
            errors.append(f"{prefix}.reason_code 必须为非空字符串")

        if not isinstance(clr.get("message"), str) or not clr["message"].strip():
            errors.append(f"{prefix}.message 必须为非空中文说明")

        if clr.get("non_gap_fallback") != "continue_checks":
            errors.append(f"{prefix}.non_gap_fallback 必须为 'continue_checks'")

        c_quotes = clr.get("source_quotes")
        if not isinstance(c_quotes, list) or len(c_quotes) == 0:
            errors.append(f"{prefix}.source_quotes 必须为非空列表")
        else:
            for q_idx, q in enumerate(c_quotes):
                if not isinstance(q, str) or not q.strip():
                    errors.append(f"{prefix}.source_quotes[{q_idx}] 必须为非空字符串")
                elif _norm_ws(q) not in norm_rule_text:
                    errors.append(
                        f"{prefix}.source_quotes[{q_idx}] 不是规则原文的精确子串: {q!r}"
                    )

    if expected_gap is not None:
        # Must preserve non-gap compliance checks
        checks = sop_payload.get("checks", [])
        if not isinstance(checks, list) or len(checks) == 0:
            errors.append(
                "存在语义缺口的规则仍须在 sop.checks 中保留不依赖缺口的正常判定分支，不得留空"
            )
        else:
            # Collect optional boolean fields gated as eq True in clarifications[*].trigger_condition
            def _collect_eq_true_fields(node: Any) -> set[str]:
                out: set[str] = set()
                if not isinstance(node, dict):
                    return out
                if str(node.get("op", "")).lower() == "eq" and node.get("value") is True and isinstance(node.get("field"), str):
                    out.add(node["field"].strip())
                for ch in node.get("children", []) if isinstance(node.get("children"), list) else []:
                    out.update(_collect_eq_true_fields(ch))
                if isinstance(node.get("child"), dict):
                    out.update(_collect_eq_true_fields(node["child"]))
                return out

            def _has_eq_false_on(node: Any, fields: set[str]) -> str | None:
                if not isinstance(node, dict):
                    return None
                if str(node.get("op", "")).lower() == "eq" and node.get("value") is False and isinstance(node.get("field"), str):
                    f = node["field"].strip()
                    if f in fields:
                        return f
                for ch in node.get("children", []) if isinstance(node.get("children"), list) else []:
                    hit = _has_eq_false_on(ch, fields)
                    if hit:
                        return hit
                if isinstance(node.get("child"), dict):
                    return _has_eq_false_on(node["child"], fields)
                return None

            clr_true_fields: set[str] = set()
            for clr in clarifications:
                if isinstance(clr, dict):
                    clr_true_fields.update(_collect_eq_true_fields(clr.get("trigger_condition")))
            for c_idx, chk in enumerate(checks):
                if isinstance(chk, dict) and isinstance(chk.get("condition"), dict):
                    bad_f = _has_eq_false_on(chk["condition"], clr_true_fields)
                    if bad_f:
                        errors.append(
                            f"sop.checks[{c_idx}].condition 禁止对已被 clarifications 拦截的布尔字段 {bad_f!r} 写 eq false（缺失该字段时会导致 step_condition_unknown），请直接省略 condition 或设为 always_true"
                        )

        # For undefined_threshold rules, forbid unauthorized borrowed numeric thresholds in sop.params
        if expected_gap == "undefined_threshold":
            params = sop_payload.get("params", {})
            for num in _extract_numeric_values(params):
                num_str = str(int(num)) if float(num).is_integer() else str(num)
                if num_str not in norm_rule_text:
                    errors.append(
                        f"sop.params 包含未经原文授权的外借数值阈值 {num!r}，严禁借用其他规则的阈值补齐语义缺口"
                    )

    return errors
