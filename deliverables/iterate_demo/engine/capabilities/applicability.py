"""Short-circuiting applicability evaluator (cap.applicability_eval@1.0.0).

Pure deterministic implementation with zero rule_id hardcoding.
Evaluates applicability strictly from declared metadata (never guesses from images).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from engine.capabilities.registry import register_capability
from engine.capabilities.text_model import normalize_text


def _get_field(metadata: dict[str, Any], field: str) -> tuple[bool, Any]:
    """Read a field (supports dot-notation) from metadata. Returns (present, value)."""
    cur: Any = metadata
    for part in field.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    if cur is None:
        return False, None
    if isinstance(cur, str) and not normalize_text(cur):
        return False, None
    return True, cur


def _to_dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def _norm_cmp_val(value: Any) -> Any:
    if isinstance(value, str):
        return normalize_text(value)
    return value


@register_capability(
    cap_id="cap.applicability_eval",
    version="1.0.0",
    category="applicability",
    description="基于申报 metadata 的三值逻辑适用性求值器（applicable / not_applicable / unknown），支持 AND 已知假条件短路与 OR 已知真条件短路",
    input_schema={"expr": "dict | null", "metadata": "dict"},
    params_schema={},
)
def evaluate_applicability(
    expr: dict[str, Any] | None,
    metadata: dict[str, Any],
) -> tuple[str, list[str]]:
    """Evaluate applicability expression against declared metadata.

    Returns:
        (status, missing_fields) where status in {"applicable", "not_applicable", "unknown"}.
    """
    if expr is None:
        return "applicable", []
    if not isinstance(expr, dict):
        raise ValueError("applicability expr 必须为 dict 或 None")

    raw_op = expr.get("op")
    if not isinstance(raw_op, str) or not raw_op.strip():
        raise ValueError(f"Unsupported applicability operator: {raw_op!r}")
    op_lower = raw_op.strip().lower()
    op = op_lower

    if op == "always_true":
        return "applicable", []
    if op == "always_false":
        return "not_applicable", []

    if op == "and":
        children = expr.get("children", [])
        if not isinstance(children, list):
            raise ValueError("AND.children 必须为列表")
        missing: list[str] = []
        has_unknown = False
        for child in children:
            c_status, c_missing = evaluate_applicability(child, metadata)
            # Key short-circuit rule: any definite False -> immediately not_applicable
            if c_status == "not_applicable":
                return "not_applicable", []
            if c_status == "unknown":
                has_unknown = True
                missing.extend(c_missing)
        if has_unknown:
            return "unknown", sorted(set(missing))
        return "applicable", []

    if op == "or":
        children = expr.get("children", [])
        if not isinstance(children, list):
            raise ValueError("OR.children 必须为列表")
        missing = []
        has_unknown = False
        for child in children:
            c_status, c_missing = evaluate_applicability(child, metadata)
            if c_status == "applicable":
                return "applicable", []
            if c_status == "unknown":
                has_unknown = True
                missing.extend(c_missing)
        if has_unknown:
            return "unknown", sorted(set(missing))
        return "not_applicable", []

    if op == "not":
        child = expr.get("child")
        c_status, c_missing = evaluate_applicability(child, metadata)
        if c_status == "applicable":
            return "not_applicable", []
        if c_status == "not_applicable":
            return "applicable", []
        return "unknown", c_missing

    field = expr.get("field") or expr.get("left")
    if not isinstance(field, str) or not field.strip():
        raise ValueError(f"比较算子 '{op}' 缺少合法 field")
    field = field.strip()
    if field.startswith("metadata."):
        field = field[len("metadata.") :]
    target_val = expr["value"] if "value" in expr else expr.get("right")

    present, raw_val = _get_field(metadata, field)
    if not present:
        return "unknown", [field]

    if op == "exists":
        return "applicable", []

    if op == "eq":
        return ("applicable", []) if _norm_cmp_val(raw_val) == _norm_cmp_val(target_val) else ("not_applicable", [])

    if op == "ne":
        return ("applicable", []) if _norm_cmp_val(raw_val) != _norm_cmp_val(target_val) else ("not_applicable", [])

    if op == "in":
        targets = target_val if target_val is not None else []
        if not isinstance(targets, list):
            raise ValueError("in 算子的 value 必须为列表")
        norm_targets = [_norm_cmp_val(t) for t in targets]
        return ("applicable", []) if _norm_cmp_val(raw_val) in norm_targets else ("not_applicable", [])

    if op == "not_in":
        targets = target_val if target_val is not None else []
        if not isinstance(targets, list):
            raise ValueError("not_in 算子的 value 必须为列表")
        norm_targets = [_norm_cmp_val(t) for t in targets]
        return ("applicable", []) if _norm_cmp_val(raw_val) not in norm_targets else ("not_applicable", [])

    if op in ("gt", "ge", "lt", "le"):
        actual_dec = _to_dec(raw_val)
        target_dec = _to_dec(target_val)
        if actual_dec is None or target_dec is None:
            return "unknown", [field]
        if op == "gt":
            ok = actual_dec > target_dec
        elif op == "ge":
            ok = actual_dec >= target_dec
        elif op == "lt":
            ok = actual_dec < target_dec
        else:
            ok = actual_dec <= target_dec
        return ("applicable", []) if ok else ("not_applicable", [])

    raise ValueError(f"Unsupported applicability operator: {op!r}")
