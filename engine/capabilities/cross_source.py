"""Cross-source consistency, voided-record filtering, and conflict detection.

Provides cap.cross_source_match@1.0.0.
Pure deterministic implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

import re
from typing import Any

from engine.capabilities.registry import make_outcome, register_capability
from engine.capabilities.text_model import _contains_wildcard, normalize_model, normalize_text

_NON_NEG_INT_RE = re.compile(r"^\d+$")


def filter_valid_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter out records explicitly marked as voided (is_voided=True)."""
    return [r for r in records if not bool(r.get("is_voided", False))]


def _norm_field_val(value: Any) -> Any:
    if isinstance(value, str):
        cleaned = normalize_text(value)
        return cleaned if cleaned else None
    return value


def detect_valid_conflicts(
    records: list[dict[str, Any]],
    group_key: str,
    compare_fields: list[str],
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect conflicts among non-voided records sharing the same group_key."""
    cap_ref = "cap.cross_source_match@1.0.0"
    valid = filter_valid_records(records)
    if len(valid) <= 1:
        return make_outcome(
            status="pass",
            reason_code="no_valid_conflict",
            reason="有效未作废材料不存在同组字段冲突",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in valid:
        if not group_key or group_key == "*":
            gval = "*"
        else:
            raw_g = _norm_field_val(rec.get(group_key))
            if raw_g is None:
                continue
            gval = str(raw_g)
        groups.setdefault(gval, []).append(rec)

    for gval, items in groups.items():
        if len(items) <= 1:
            continue
        for field in compare_fields:
            distinct_vals = {
                _norm_field_val(it.get(field))
                for it in items
                if _norm_field_val(it.get(field)) is not None
            }
            if len(distinct_vals) > 1:
                sorted_vals = sorted(str(v) for v in distinct_vals)
                return make_outcome(
                    status="ambiguous",
                    reason_code="valid_material_conflict",
                    reason=f"分组 '{gval}' 内多份未作废材料的 '{field}' 字段存在冲突: {sorted_vals}",
                    capability_ref=cap_ref,
                    evidence=evidence,
                )

    return make_outcome(
        status="pass",
        reason_code="no_valid_conflict",
        reason="所有有效未作废材料在指定字段上均无冲突",
        capability_ref=cap_ref,
        evidence=evidence,
    )


@register_capability(
    cap_id="cap.cross_source_match",
    version="1.0.0",
    category="cross_source",
    description="跨材料一致性核验与作废排除/冲突检测（all_equal / set_equal_models / pair_map_exact / member_in_list / unique_nonempty / int_in_closed_range）",
    input_schema={"sources": "dict"},
    params_schema={
        "mode": "string",
        "params": "optional dict",
    },
)
def check_cross_source_consistency(
    sources: dict[str, Any],
    mode: str,
    params: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministic cross-source consistency check."""
    cap_ref = "cap.cross_source_match@1.0.0"
    cfg = params or {}

    if mode == "detect_valid_conflicts":
        return detect_valid_conflicts(
            records=sources.get("records", []),
            group_key=str(cfg.get("group_key", "*")),
            compare_fields=list(cfg.get("compare_fields", [])),
            evidence=evidence,
        )

    if mode == "all_equal":
        raw_values = sources.get("values")
        if not isinstance(raw_values, list) or len(raw_values) < 2:
            return make_outcome("ambiguous", "cross_source_insufficient", "参与跨源比对的值数量不足", cap_ref, evidence)
        use_model = bool(cfg.get("use_model_norm", False))
        norm_fn = normalize_model if use_model else normalize_text
        normed = []
        for idx, val in enumerate(raw_values):
            if val is None or not isinstance(val, str) or not normalize_text(val):
                return make_outcome("reject", "cross_source_value_missing", f"第 {idx + 1} 方来源值缺失", cap_ref, evidence)
            normed.append(norm_fn(val))
        if len(set(normed)) == 1:
            return make_outcome("pass", "cross_source_all_equal", f"各方来源值完全一致: {normed[0]}", cap_ref, evidence)
        return make_outcome("reject", "cross_source_mismatch", f"跨源比对不一致: {normed}", cap_ref, evidence)

    if mode == "set_equal_models":
        actual = sources.get("actual_models")
        declared = sources.get("declared_models")
        if not isinstance(declared, list) or not declared:
            return make_outcome("ambiguous", "declared_models_missing", "申报组件型号集合缺失", cap_ref, evidence)
        if not isinstance(actual, list):
            return make_outcome("ambiguous", "actual_models_missing", "包装组件型号列表不可确认", cap_ref, evidence)
        actual_set = {normalize_model(m) for m in actual if isinstance(m, str) and normalize_text(m)}
        declared_set = {normalize_model(m) for m in declared if isinstance(m, str) and normalize_text(m)}
        if actual_set == declared_set:
            return make_outcome("pass", "model_set_matched", f"组件型号集合完全一致 ({len(declared_set)} 项)", cap_ref, evidence)
        missing = sorted(declared_set - actual_set)
        extra = sorted(actual_set - declared_set)
        return make_outcome("reject", "model_set_mismatch", f"组件型号集合不一致：缺少 {missing}，多出 {extra}", cap_ref, evidence)

    if mode == "pair_map_exact":
        has_unreadable = bool(cfg.get("has_unreadable", False))

        def _coerce_pair_map(raw: Any) -> dict[str, Any] | None:
            if isinstance(raw, dict):
                return raw
            if isinstance(raw, list):
                out_map: dict[str, Any] = {}
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    cid = (
                        item.get("component_id")
                        or item.get("id")
                        or item.get("key")
                        or item.get("component")
                    )
                    val = (
                        item.get("model")
                        or item.get("declared_model")
                        or item.get("value")
                        or item.get("code")
                    )
                    if cid is not None and str(cid).strip():
                        out_map[str(cid).strip()] = val
                return out_map if out_map else None
            return None

        raw_actual = (
            sources.get("actual_pairs")
            if sources.get("actual_pairs") is not None
            else sources.get("certificate_pairs")
            if sources.get("certificate_pairs") is not None
            else sources.get("observed_pairs")
            if sources.get("observed_pairs") is not None
            else sources.get("actual")
        )
        raw_declared = (
            sources.get("declared_pairs")
            if sources.get("declared_pairs") is not None
            else sources.get("declared_components")
            if sources.get("declared_components") is not None
            else sources.get("declared")
        )
        actual_map = _coerce_pair_map(raw_actual)
        declared_map = _coerce_pair_map(raw_declared)
        if not isinstance(declared_map, dict) or not declared_map:
            return make_outcome("ambiguous", "declared_pairs_missing", "申报组件配对清单缺失", cap_ref, evidence)
        if not isinstance(actual_map, dict):
            return make_outcome("ambiguous", "actual_pairs_missing", "证明文件组件配对表不可确认", cap_ref, evidence)
        norm_actual = {
            normalize_text(str(k)): normalize_model(str(v))
            for k, v in actual_map.items()
            if isinstance(v, str) and normalize_text(v)
        }
        norm_declared = {
            normalize_text(str(k)): normalize_model(str(v))
            for k, v in declared_map.items()
            if isinstance(v, str) and normalize_text(v)
        }
        # Confirmed contradiction / mismatch overrides partial unreadability
        for k, v in norm_actual.items():
            if k not in norm_declared or norm_declared[k] != v:
                return make_outcome(
                    "reject",
                    "pair_map_mismatch",
                    f"组件配对存在明确错配或多余项（{k}: 实际 {v} vs 申报 {norm_declared.get(k)}）：实际 {norm_actual} != 申报 {norm_declared}",
                    cap_ref,
                    evidence,
                )
        if norm_actual == norm_declared:
            return make_outcome("pass", "pair_map_exact_ok", "组件 ID 与型号逐项配对完全一致", cap_ref, evidence)
        if has_unreadable:
            return make_outcome(
                "ambiguous",
                "pair_map_partial_unreadable",
                f"存在被遮挡或不可读的组件配对记录，且已读部分未见矛盾（已读 {norm_actual}，申报 {norm_declared}）",
                cap_ref,
                evidence,
            )
        return make_outcome("reject", "pair_map_mismatch", f"组件配对不一致：实际 {norm_actual} != 申报 {norm_declared}", cap_ref, evidence)

    if mode == "member_in_list":
        target = sources.get("target_model")
        covered = sources.get("covered_models")
        reject_wildcard = bool(cfg.get("reject_wildcard", True))
        if target is None or not isinstance(target, str) or not normalize_text(target):
            return make_outcome("ambiguous", "target_model_missing", "待查目标型号缺失", cap_ref, evidence)
        if not isinstance(covered, list) or len(covered) == 0:
            return make_outcome("reject", "covered_models_empty", "覆盖型号列表为空", cap_ref, evidence)
        norm_target = normalize_model(target)
        valid_covered: list[str] = []
        for item in covered:
            if not isinstance(item, str) or not normalize_text(item):
                continue
            cleaned = normalize_text(item)
            if reject_wildcard and _contains_wildcard(cleaned):
                continue
            valid_covered.append(normalize_model(cleaned))
        if norm_target in valid_covered:
            return make_outcome("pass", "model_in_covered_list", f"目标型号 '{target}' 包含在有效覆盖型号列表中", cap_ref, evidence)
        return make_outcome("reject", "model_not_in_covered_list", f"目标型号 '{target}' 未在完整覆盖型号列表中匹配", cap_ref, evidence)

    if mode == "unique_nonempty":
        serials = sources.get("serials")
        expected_count = sources.get("expected_count", cfg.get("expected_count"))
        if not isinstance(serials, list):
            return make_outcome("ambiguous", "serials_unknown", "序列号列表无法确认", cap_ref, evidence)
        cleaned_list: list[str] = []
        for idx, s in enumerate(serials):
            if s is None or not isinstance(s, str) or not normalize_text(s):
                return make_outcome("reject", "serial_missing", f"第 {idx + 1} 件商品缺少可读序列号", cap_ref, evidence)
            cleaned_list.append(normalize_text(s))
        if expected_count is not None and not isinstance(expected_count, bool):
            if len(cleaned_list) != int(expected_count):
                return make_outcome("reject", "serial_count_mismatch", f"有效序列号数量 {len(cleaned_list)} != 申报件数 {expected_count}", cap_ref, evidence)
        if len(set(cleaned_list)) != len(cleaned_list):
            return make_outcome("reject", "serial_duplicated", f"存在重复序列号: {cleaned_list}", cap_ref, evidence)
        return make_outcome("pass", "serials_unique_ok", f"全部 {len(cleaned_list)} 个序列号均非空且互不相同", cap_ref, evidence)

    if mode == "int_in_closed_range":
        raw_val = sources.get("value")
        raw_low = sources.get("low", cfg.get("low"))
        raw_high = sources.get("high", cfg.get("high"))
        if raw_val is None or raw_low is None or raw_high is None:
            return make_outcome("ambiguous", "int_range_missing", "整数批次号或允许区间缺失", cap_ref, evidence)
        if isinstance(raw_val, bool) or isinstance(raw_low, bool) or isinstance(raw_high, bool):
            return make_outcome("reject", "int_range_bool_invalid", "整数批次号或区间边界不能为布尔值", cap_ref, evidence)
        s_val = normalize_text(str(raw_val))
        s_low = normalize_text(str(raw_low))
        s_high = normalize_text(str(raw_high))
        if not (_NON_NEG_INT_RE.match(s_val) and _NON_NEG_INT_RE.match(s_low) and _NON_NEG_INT_RE.match(s_high)):
            return make_outcome("reject", "int_range_format_invalid", f"批次号或区间边界不是合法非负整数: value={s_val!r}, low={s_low!r}, high={s_high!r}", cap_ref, evidence)
        v, lo, hi = int(s_val), int(s_low), int(s_high)
        if lo > hi:
            return make_outcome("reject", "int_range_reversed", f"允许区间非法: {lo} > {hi}", cap_ref, evidence)
        if lo <= v <= hi:
            return make_outcome("pass", "int_in_closed_range_ok", f"数字批次号 {v} 位于闭区间 [{lo}, {hi}] 内", cap_ref, evidence)
        return make_outcome("reject", "int_out_of_closed_range", f"数字批次号 {v} 超出闭区间 [{lo}, {hi}]", cap_ref, evidence)

    raise ValueError(f"Unsupported cross-source consistency mode: {mode!r}")
