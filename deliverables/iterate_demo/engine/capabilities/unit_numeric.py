"""Exact Decimal unit conversion and numeric relation capabilities.

Provides cap.unit_convert@1.0.0 and cap.numeric_relation@1.0.0.
Pure deterministic implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from engine.capabilities.registry import make_outcome, register_capability


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        try:
            d = Decimal(str(value))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            d = Decimal(cleaned)
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    return None


@register_capability(
    cap_id="cap.unit_convert",
    version="1.0.0",
    category="numeric",
    description="使用 Decimal 进行精确单位换算，拒绝任何不在显式 allowed_conversions 内的隐式换算",
    input_schema={
        "value": "string | int | float | Decimal",
        "from_unit": "string",
        "to_unit": "string",
    },
    params_schema={
        "allowed_conversions": "dict[tuple[str, str], str]",
    },
)
def convert_unit(
    value: str | int | float | Decimal,
    from_unit: str,
    to_unit: str,
    allowed_conversions: dict[tuple[str, str], str],
) -> Decimal | None:
    """Convert value from from_unit to to_unit using Decimal and explicit table only."""
    dec = _to_decimal(value)
    if dec is None:
        return None
    if not isinstance(from_unit, str) or not isinstance(to_unit, str):
        return None
    src = from_unit.strip()
    dst = to_unit.strip()
    if not src or not dst:
        return None
    if src == dst:
        return dec
    factor_str = allowed_conversions.get((src, dst))
    if factor_str is None:
        return None
    factor = _to_decimal(factor_str)
    if factor is None:
        return None
    return dec * factor


@register_capability(
    cap_id="cap.numeric_relation",
    version="1.0.0",
    category="numeric",
    description="基于 Decimal 的 5 种精确数值关系裁决：exact_equal / le_positive / in_closed_range / sum_percent_100 / relative_tolerance",
    input_schema={"values": "dict"},
    params_schema={
        "operator": "string (exact_equal | le_positive | in_closed_range | sum_percent_100 | relative_tolerance)",
        "params": "dict",
    },
)
def check_numeric_relation(
    values: dict[str, Any],
    operator: str,
    params: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate deterministic Decimal numeric relation."""
    cap_ref = "cap.numeric_relation@1.0.0"
    cfg = params or {}

    if operator == "exact_equal":
        a = _to_decimal(values.get("a"))
        b = _to_decimal(values.get("b"))
        if a is None or b is None:
            return make_outcome(
                "ambiguous",
                "numeric_value_missing",
                "参与精确相等比较的数值缺失或非法",
                cap_ref,
                evidence,
            )
        if a == b:
            return make_outcome(
                "pass",
                "numeric_exact_equal",
                f"数值精确相等: {a} == {b}",
                cap_ref,
                evidence,
            )
        return make_outcome(
            "reject",
            "numeric_not_equal",
            f"数值不相等（零容差）: {a} != {b}",
            cap_ref,
            evidence,
        )

    if operator == "le_positive":
        a = _to_decimal(values.get("a"))
        b = _to_decimal(values.get("b"))
        if a is None or b is None:
            return make_outcome(
                "ambiguous",
                "numeric_value_missing",
                "参与正数比较的数值缺失或非法",
                cap_ref,
                evidence,
            )
        if a <= Decimal("0") or b <= Decimal("0"):
            return make_outcome(
                "reject",
                "numeric_non_positive",
                f"数值必须均为正数，实际为 a={a}, b={b}",
                cap_ref,
                evidence,
            )
        if a <= b:
            return make_outcome(
                "pass",
                "numeric_le_positive_ok",
                f"正数关系满足: {a} <= {b}",
                cap_ref,
                evidence,
            )
        return make_outcome(
            "reject",
            "numeric_le_positive_failed",
            f"正数关系不满足: {a} > {b}",
            cap_ref,
            evidence,
        )

    if operator == "in_closed_range":
        target = _to_decimal(values.get("target"))
        low = _to_decimal(values.get("low", cfg.get("low")))
        high = _to_decimal(values.get("high", cfg.get("high")))
        if target is None or low is None or high is None:
            return make_outcome(
                "ambiguous",
                "range_value_missing",
                "区间比较的目标值或边界值缺失或非法",
                cap_ref,
                evidence,
            )
        if low > high:
            return make_outcome(
                "reject",
                "range_bounds_invalid",
                f"区间边界非法: low={low} > high={high}",
                cap_ref,
                evidence,
            )
        if low <= target <= high:
            return make_outcome(
                "pass",
                "numeric_in_closed_range",
                f"数值 {target} 位于闭区间 [{low}, {high}] 内",
                cap_ref,
                evidence,
            )
        return make_outcome(
            "reject",
            "numeric_out_of_range",
            f"数值 {target} 超出闭区间 [{low}, {high}]",
            cap_ref,
            evidence,
        )

    if operator == "sum_percent_100":
        raw_items = values.get("items")
        if not isinstance(raw_items, list) or len(raw_items) == 0:
            return make_outcome(
                "reject",
                "percent_items_missing",
                "百分比组成项为空或缺失",
                cap_ref,
                evidence,
            )
        total = Decimal("0")
        for idx, raw in enumerate(raw_items):
            if raw is None:
                return make_outcome(
                    "reject",
                    "percent_item_null",
                    f"第 {idx + 1} 项百分比缺失（严禁按 0 处理）",
                    cap_ref,
                    evidence,
                )
            d = _to_decimal(raw)
            if d is None:
                return make_outcome(
                    "reject",
                    "percent_item_invalid",
                    f"第 {idx + 1} 项百分比数值非法: {raw!r}",
                    cap_ref,
                    evidence,
                )
            if d < Decimal("0") or d > Decimal("100"):
                return make_outcome(
                    "reject",
                    "percent_item_out_of_bounds",
                    f"第 {idx + 1} 项百分比 {d} 超出 [0, 100] 范围",
                    cap_ref,
                    evidence,
                )
            total += d
        if total == Decimal("100"):
            return make_outcome(
                "pass",
                "percent_sum_100_ok",
                "各组成项百分比合法且合计恰好为 100%",
                cap_ref,
                evidence,
            )
        return make_outcome(
            "reject",
            "percent_sum_not_100",
            f"各组成项百分比合计为 {total}%，不等于 100%",
            cap_ref,
            evidence,
        )

    if operator == "relative_tolerance":
        a = _to_decimal(values.get("a"))
        b = _to_decimal(values.get("b"))
        max_rel_diff = _to_decimal(cfg.get("max_rel_diff"))
        if a is None or b is None or max_rel_diff is None:
            return make_outcome(
                "ambiguous",
                "relative_tolerance_value_missing",
                "相对偏差比较的数值或容差参数缺失或非法",
                cap_ref,
                evidence,
            )
        if a <= Decimal("0") or b <= Decimal("0") or max_rel_diff < Decimal("0"):
            return make_outcome(
                "reject",
                "relative_tolerance_non_positive",
                f"相对偏差比较要求待比数值均为正数且容差非负，实际为 a={a}, b={b}, max_rel_diff={max_rel_diff}",
                cap_ref,
                evidence,
            )
        diff = abs(a - b)
        limit = max(a, b) * max_rel_diff
        if diff <= limit:
            return make_outcome(
                "pass",
                "relative_tolerance_ok",
                f"相对偏差满足阈值: |{a} - {b}| = {diff} <= max({a}, {b}) * {max_rel_diff} = {limit}",
                cap_ref,
                evidence,
            )
        return make_outcome(
            "reject",
            "relative_tolerance_exceeded",
            f"相对偏差超出阈值: |{a} - {b}| = {diff} > max({a}, {b}) * {max_rel_diff} = {limit}",
            cap_ref,
            evidence,
        )

    raise ValueError(f"Unsupported numeric relation operator: {operator!r}")
