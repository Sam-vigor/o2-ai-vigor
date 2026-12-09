"""Deterministic static validator (gatekeeper) for compiled SOP artifacts.

Enforces:
- Verbatim source_quotes traceability against rule_text / general / supplement
- Strict official metadata dictionary validation on sop.applicability, checks[*].condition, and $metadata.*
- Registered capability existence, strict schema/mode/operator/required-args & dry-run contract checks
- Strict separation between sop and build_policy (B-SOP-06)
- Valid decision_order priority and conflict-first phase checks
- Clarification branch integrity for semantic-gap rules (A-REUSE-03)
- Automatic runtime dependency extraction (SOP <-> runtime deps 100% match)
"""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

from builder.clarification_handler import validate_clarification_branches

_REQUIRED_SOP_KEYS = (
    "applicability",
    "facts_to_check",
    "evidence_requirements",
    "normalization",
    "params",
    "checks",
    "decision_order",
    "label_conditions",
    "clarifications",
)

_FORBIDDEN_POLICY_KEYS_IN_SOP = {
    "atomic_capabilities",
    "reuse_decisions",
    "data_requirements",
    "labeling_plan",
    "model_and_tool_config",
    "evaluation_plugins",
    "quality_gates",
    "resource_budget",
    "promotion_conditions",
    "rollback_conditions",
    "build_policy",
    "template_only",
}

_ALLOWED_CHECK_KEYS = {
    "step_id",
    "phase",
    "cap_id",
    "cap_version",
    "args",
    "condition",
    "on_fail",
    "on_unknown",
    "source_quote",
}

_DISALLOWED_CHECK_CAPS = {"cap.text_norm", "cap.evidence_builder"}

_ALLOWED_AST_OPS = {
    "always_true",
    "always_false",
    "and",
    "or",
    "not",
    "exists",
    "eq",
    "ne",
    "in",
    "not_in",
    "gt",
    "ge",
    "lt",
    "le",
}

_ALLOWED_SPATIAL_MODES = {
    "upper_half",
    "left_of",
    "min_height_ratio",
    "no_cut_line_cross",
    "icon_count_exact",
    "same_label_box",
}

_ALLOWED_CROSS_SOURCE_MODES = {
    "detect_valid_conflicts",
    "all_equal",
    "set_equal_models",
    "pair_map_exact",
    "member_in_list",
    "unique_nonempty",
    "int_in_closed_range",
}

_ALLOWED_DATE_MODES = {"closed_interval", "plus_days", "withdrawal_boundary"}

_ALLOWED_NUMERIC_OPS = {
    "exact_equal",
    "le_positive",
    "in_closed_range",
    "sum_percent_100",
    "relative_tolerance",
}

OFFICIAL_METADATA_TOP_FIELDS = {
    "audit_unit_id",
    "sample_id",
    "rule_id",
    "rule_version",
    "review_date",
    "materials",
    "market",
    "category",
    "power_mode",
    "declared_model",
    "old_model",
    "declared_bundle_model",
    "declared_component_models",
    "declared_components",
    "declared_host_model",
    "declared_generation",
    "declared_color_name",
    "declared_sizes",
    "declared_detachable",
    "declared_quantity",
    "declared_min_age",
    "declared_capacity_ml",
    "declared_height_cm",
    "declared_length_mm",
    "declared_width_mm",
    "declared_height_mm",
    "package_longest_edge_mm",
    "declared_use",
    "required_document_version",
    "language_mode",
    "required_faces",
    "opening_face",
    "is_accessory",
    "sold_separately",
    "reusable_case",
    "target_field",
    "image_color_mode",
    "declared_material_number",
    "expected_page_count",
    "withdrawal_date",
    "production_date",
    "exception_list",
    "material_context",
    "opening_edges",
    "opening_cut_lines",
    "designated_regions",
    "scenario",
}

OFFICIAL_SCENARIO_FIELDS = {
    "scenario.has_outer_package",
    "scenario.is_single_pack",
    "scenario.is_multi_pack",
    "scenario.is_mixed_size_set",
    "scenario.is_magnetic_component",
    "scenario.has_powered_base",
    "scenario.is_practice_box",
    "scenario.uses_tag",
    "scenario.independent_sale",
    "scenario.can_disassemble_in_storage",
    "scenario.one_item_per_use",
    "scenario.declared_mark_type",
    "scenario.declared_color_version",
    "scenario.declared_state",
}

FLAT_TO_OFFICIAL_HINTS = {
    "has_outer_package": "scenario.has_outer_package",
    "is_single_pack": "scenario.is_single_pack",
    "is_multi_pack": "scenario.is_multi_pack",
    "is_mixed_size_set": "scenario.is_mixed_size_set",
    "is_magnetic_component": "scenario.is_magnetic_component",
    "has_powered_base": "scenario.has_powered_base",
    "is_practice_box": "scenario.is_practice_box",
    "uses_tag": "scenario.uses_tag",
    "independent_sale": "scenario.independent_sale",
    "can_disassemble_in_storage": "scenario.can_disassemble_in_storage",
    "one_item_per_use": "scenario.one_item_per_use",
    "mark_type": "scenario.declared_mark_type",
    "declared_mark_type": "scenario.declared_mark_type",
    "declared_color_version": "scenario.declared_color_version",
    "declared_state": "scenario.declared_state",
    "quantity": "declared_quantity",
    "model": "declared_model",
    "color": "scenario.declared_color_version",
}

_PARAM_REF_RE = re.compile(r"^\$params\.([A-Za-z_][A-Za-z0-9_]*)$")


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _is_ref_str(val: Any, prefix: str) -> bool:
    return isinstance(val, str) and val.strip().startswith(prefix)


def _is_dynamic_ref(val: Any) -> bool:
    return isinstance(val, str) and (
        val.strip().startswith("$facts.")
        or val.strip().startswith("$metadata.")
        or val.strip().startswith("$step.")
    )


def _is_valid_official_metadata_path(field_path: str) -> tuple[bool, str | None]:
    clean = field_path.strip()
    if clean.startswith("metadata."):
        clean = clean[len("metadata.") :]
    if clean in OFFICIAL_METADATA_TOP_FIELDS or clean in OFFICIAL_SCENARIO_FIELDS:
        return True, None
    if clean.startswith("material_context.") and len(clean) > len("material_context."):
        return True, None
    hint = FLAT_TO_OFFICIAL_HINTS.get(clean)
    if hint:
        return False, f"非法元数据字段路径 {field_path!r}，官方字段字典对应路径应为 {hint!r}"
    return False, f"未知元数据字段路径 {field_path!r}，不在官方《元数据字段字典》白名单内"


def _validate_expr_ast(
    expr: Any,
    loc: str,
    *,
    require_official_metadata: bool,
    allow_facts: bool,
    allowed_metadata_fields: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(expr, dict):
        return [f"{loc} 必须为表达式对象 dict，实际为 {type(expr).__name__}"]

    raw_op = expr.get("op")
    if not isinstance(raw_op, str) or not raw_op.strip():
        return [f"{loc} 缺少有效算子 op（禁止使用 {{\"var\": ...}} 无 op 节点，必须写明 eq/ne/AND/OR/NOT 等）"]

    op = raw_op.strip().lower()
    if op not in _ALLOWED_AST_OPS:
        return [f"{loc}.op 不受支持: {raw_op!r}，允许值为 {sorted(_ALLOWED_AST_OPS)}"]

    if op in ("always_true", "always_false"):
        return errors

    if op in ("and", "or"):
        children = expr.get("children")
        if not isinstance(children, list) or len(children) == 0:
            return [f"{loc}.children 必须为非空表达式列表"]
        for i, child in enumerate(children):
            errors.extend(
                _validate_expr_ast(
                    child,
                    f"{loc}.children[{i}]",
                    require_official_metadata=require_official_metadata,
                    allow_facts=allow_facts,
                    allowed_metadata_fields=allowed_metadata_fields,
                )
            )
        return errors

    if op == "not":
        if not isinstance(expr.get("child"), dict):
            return [f"{loc}.child 必须为表达式对象"]
        return _validate_expr_ast(
            expr["child"],
            f"{loc}.child",
            require_official_metadata=require_official_metadata,
            allow_facts=allow_facts,
            allowed_metadata_fields=allowed_metadata_fields,
        )

    field = expr.get("field") or expr.get("left")
    if not isinstance(field, str) or not field.strip():
        errors.append(f"{loc} (op={op}) 缺少非空 field 字段")
        return errors
    field = field.strip()

    if require_official_metadata:
        clean_f = field[len("metadata.") :] if field.startswith("metadata.") else field
        if allow_facts and (clean_f == "facts" or clean_f.startswith("facts.")):
            pass
        else:
            ok, msg = _is_valid_official_metadata_path(clean_f)
            if not ok and msg:
                errors.append(f"{loc}: {msg}")
            elif allowed_metadata_fields is not None and clean_f not in allowed_metadata_fields:
                errors.append(
                    f"{loc}: 字段 {clean_f!r} 不在当前规则声明的 required_metadata ({sorted(allowed_metadata_fields)}) 中，禁止编造额外适用条件"
                )

    if op in ("eq", "ne", "gt", "ge", "lt", "le"):
        if "value" not in expr and "right" not in expr:
            errors.append(f"{loc} (op={op}) 缺少比较目标 'value'")
    elif op in ("in", "not_in"):
        val = expr.get("value") if "value" in expr else expr.get("right")
        if not isinstance(val, list):
            errors.append(f"{loc} (op={op}) 的 'value' 必须为列表")

    return errors


def validate_source_quotes(
    quotes: list[str],
    rule_text: str,
    general_text: str,
    supplement_text: str,
) -> list[str]:
    """Ensure source_quotes is non-empty and every quote is a verbatim substring."""
    errors: list[str] = []
    if not isinstance(quotes, list) or len(quotes) == 0:
        return ["source_quotes 必须为非空字符串列表"]

    norm_rule = _norm_ws(rule_text)
    norm_general = _norm_ws(general_text)
    norm_supp = _norm_ws(supplement_text)

    matched_rule_count = 0
    for idx, q in enumerate(quotes):
        if not isinstance(q, str) or not q.strip():
            errors.append(f"source_quotes[{idx}] 必须为非空字符串")
            continue
        nq = _norm_ws(q)
        if len(nq) < 4:
            errors.append(f"source_quotes[{idx}] 过短，需提供有意义的原文片段: {q!r}")
            continue
        if nq in norm_rule:
            matched_rule_count += 1
        elif nq in norm_general or nq in norm_supp:
            continue
        else:
            errors.append(
                f"source_quotes[{idx}] 无法在规则原文、总则或补充说明中精确匹配: {q!r}"
            )

    if matched_rule_count == 0:
        errors.append("source_quotes 中至少应包含一条来自当前规则原文的精确子串")

    return errors


def _collect_param_refs(obj: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(obj, str):
        m = _PARAM_REF_RE.match(obj.strip())
        if m:
            refs.append(m.group(1))
    elif isinstance(obj, dict):
        for v in obj.values():
            refs.extend(_collect_param_refs(v))
    elif isinstance(obj, list):
        for item in obj:
            refs.extend(_collect_param_refs(item))
    return refs


def _collect_metadata_refs(obj: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith("$metadata."):
            refs.append(s[len("$metadata.") :])
    elif isinstance(obj, dict):
        for v in obj.values():
            refs.extend(_collect_metadata_refs(v))
    elif isinstance(obj, list):
        for item in obj:
            refs.extend(_collect_metadata_refs(item))
    return refs


def _resolve_params_preview(obj: Any, params: dict[str, Any]) -> Any:
    if isinstance(obj, str):
        m = _PARAM_REF_RE.match(obj.strip())
        if m and m.group(1) in params:
            return copy.deepcopy(params[m.group(1)])
        return obj
    if isinstance(obj, dict):
        return {k: _resolve_params_preview(v, params) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_params_preview(v, params) for v in obj]
    return obj


def _to_finite_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def _validate_resolved_check_contract(
    cap_id: str,
    resolved_args: dict[str, Any],
    prefix: str,
) -> list[str]:
    """Validate capability-specific mode/operator/required-args/types & run compile-time contract checks."""
    errors: list[str] = []

    if cap_id == "cap.applicability_eval":
        expr = resolved_args.get("expr")
        errors.extend(
            _validate_expr_ast(
                expr,
                f"{prefix}.args.expr",
                require_official_metadata=False,
                allow_facts=True,
            )
        )
        meta_val = resolved_args.get("metadata")
        if not isinstance(meta_val, dict) and not _is_dynamic_ref(meta_val):
            errors.append(f"{prefix}.args.metadata 必须为字典或 $facts.*/$metadata.* 引用")

    elif cap_id == "cap.carrier_threshold":
        thresh = resolved_args.get("threshold_mm")
        thresh_dec = _to_finite_decimal(thresh)
        if thresh_dec is None or thresh_dec <= Decimal("0"):
            errors.append(
                f"{prefix}.args.threshold_mm 必须解析为正数常量（通过 $params.<key> 定义），实际为 {thresh!r}"
            )
        for req_k in ("size_mm", "on_outer_package", "on_attached_tag", "tag_connected"):
            if req_k not in resolved_args:
                errors.append(f"{prefix}.args 缺少 cap.carrier_threshold 必填参数 {req_k!r}")

    elif cap_id == "cap.model_norm":
        if "actual" not in resolved_args:
            errors.append(f"{prefix}.args 缺少 cap.model_norm 必填参数 'actual'")

    elif cap_id == "cap.pattern_format":
        if "raw" not in resolved_args:
            errors.append(f"{prefix}.args 缺少 cap.pattern_format 必填参数 'raw'")
        pat = resolved_args.get("pattern")
        if not isinstance(pat, str) or not pat.strip():
            errors.append(f"{prefix}.args.pattern 必须为非空正则表达式字符串")
        else:
            try:
                re.compile(pat)
            except re.error as exc:
                errors.append(f"{prefix}.args.pattern 正则表达式非法: {exc}")

    elif cap_id == "cap.fixed_phrase":
        for lk in ("required", "ordered_steps"):
            if lk in resolved_args and resolved_args[lk] is not None and not isinstance(resolved_args[lk], list):
                errors.append(f"{prefix}.args.{lk} 必须为字符串列表或 null")
        if "forbidden_pairs" in resolved_args and resolved_args["forbidden_pairs"] is not None:
            if not isinstance(resolved_args["forbidden_pairs"], list):
                errors.append(f"{prefix}.args.forbidden_pairs 必须为二元组列表或 null")
        has_any = any(
            resolved_args.get(k) not in (None, [], "")
            for k in ("required", "forbidden_pairs", "ordered_steps", "phrase")
        )
        if not has_any:
            errors.append(
                f"{prefix}.args 必须至少设置 required / forbidden_pairs / ordered_steps 之一"
            )
        if "phrase" not in resolved_args and "texts" not in resolved_args:
            errors.append(f"{prefix}.args 缺少 cap.fixed_phrase 必填参数 'texts'")

    elif cap_id == "cap.spatial_visual":
        mode = resolved_args.get("mode")
        if not isinstance(mode, str) or mode not in _ALLOWED_SPATIAL_MODES:
            errors.append(
                f"{prefix}.args.mode 非法或不受支持: {mode!r}，允许值为 {sorted(_ALLOWED_SPATIAL_MODES)}"
            )
        if "visual_facts" not in resolved_args:
            errors.append(f"{prefix}.args 缺少 cap.spatial_visual 必填参数 'visual_facts'")
        p_dict = resolved_args.get("params") if isinstance(resolved_args.get("params"), dict) else {}
        if mode == "icon_count_exact":
            exp_cnt = p_dict.get("expected_count", resolved_args.get("expected_count"))
            if isinstance(exp_cnt, bool) or not isinstance(exp_cnt, int) or exp_cnt < 0:
                errors.append(
                    f"{prefix}.args (mode='icon_count_exact') 必须提供非负整数 expected_count（实际 {exp_cnt!r}）"
                )
        elif mode == "min_height_ratio":
            ratio = _to_finite_decimal(p_dict.get("ratio", resolved_args.get("ratio")))
            if ratio is None or ratio <= Decimal("0"):
                errors.append(
                    f"{prefix}.args (mode='min_height_ratio') 必须提供正数 ratio（实际 {p_dict.get('ratio')!r}）"
                )

    elif cap_id == "cap.cross_source_match":
        mode = resolved_args.get("mode")
        if not isinstance(mode, str) or mode not in _ALLOWED_CROSS_SOURCE_MODES:
            errors.append(
                f"{prefix}.args.mode 非法或不受支持: {mode!r}，允许值为 {sorted(_ALLOWED_CROSS_SOURCE_MODES)}"
            )
        sources = resolved_args.get("sources")
        if not isinstance(sources, dict) and not _is_dynamic_ref(sources):
            errors.append(f"{prefix}.args 缺少合法 'sources'（应为字典或 $facts.* 引用）")
        if isinstance(sources, dict) and mode in ("member_in_list", "pair_map_exact"):
            required = (
                (("target_model", "member", "item", "target", "actual", "model"),
                 ("covered_models", "list", "candidates", "models", "covered"))
                if mode == "member_in_list" else
                (("actual_pairs", "certificate", "certificate_pairs", "observed_pairs", "actual"),
                 ("declared_pairs", "declared", "declared_components"))
            )
            for names in required:
                if not any(name in sources for name in names):
                    errors.append(f"{prefix}.args.sources 缺少 {mode} 必填字段 {names[0]}")

    elif cap_id == "cap.date_interval":
        mode = resolved_args.get("mode", "closed_interval")
        if not isinstance(mode, str) or mode not in _ALLOWED_DATE_MODES:
            errors.append(
                f"{prefix}.args.mode 非法或不受支持: {mode!r}，允许值为 {sorted(_ALLOWED_DATE_MODES)}"
            )
        if resolved_args.get("target_date") is None:
            errors.append(f"{prefix}.args.target_date 不能为 null（通常应为 '$metadata.review_date'）")
        if mode == "closed_interval":
            if resolved_args.get("start_date") is None:
                errors.append(f"{prefix}.args (mode='closed_interval') 的 start_date 不能缺失或为 null")
            if resolved_args.get("end_date") is None:
                errors.append(f"{prefix}.args (mode='closed_interval') 的 end_date 不能缺失或为 null")
        elif mode == "plus_days":
            if resolved_args.get("base_date") is None and resolved_args.get("start_date") is None:
                errors.append(f"{prefix}.args (mode='plus_days') 必须提供非空 base_date/start_date")
            md = resolved_args.get("max_days")
            if isinstance(md, bool) or not isinstance(md, int) or md < 0:
                errors.append(f"{prefix}.args (mode='plus_days') 的 max_days 必须为非负整数，实际 {md!r}")
        elif mode == "withdrawal_boundary":
            for dk in ("withdrawal_date", "issue_date", "start_date", "end_date"):
                if resolved_args.get(dk) is None:
                    errors.append(
                        f"{prefix}.args (mode='withdrawal_boundary') 必须绑定非空 {dk}（禁止填 null）"
                    )

    elif cap_id == "cap.numeric_relation":
        op = resolved_args.get("operator")
        if not isinstance(op, str) or op not in _ALLOWED_NUMERIC_OPS:
            errors.append(
                f"{prefix}.args.operator 非法或不受支持: {op!r}，允许值为 {sorted(_ALLOWED_NUMERIC_OPS)}"
            )
        vals = resolved_args.get("values")
        if not isinstance(vals, dict) and not _is_dynamic_ref(vals) and "a" not in resolved_args:
            errors.append(f"{prefix}.args 缺少 cap.numeric_relation 必填参数 'values'")
        p_dict = resolved_args.get("params") if isinstance(resolved_args.get("params"), dict) else {}
        if op == "relative_tolerance":
            rel = _to_finite_decimal(
                p_dict.get("max_rel_diff", resolved_args.get("max_rel_diff", p_dict.get("tolerance")))
            )
            if rel is None or rel < Decimal("0"):
                errors.append(
                    f"{prefix}.args (operator='relative_tolerance') 必须提供非负参数 max_rel_diff"
                )

    elif cap_id == "cap.unit_convert":
        for req_k in ("value", "from_unit", "to_unit"):
            if req_k not in resolved_args:
                errors.append(f"{prefix}.args 缺少 cap.unit_convert 必填参数 {req_k!r}")
        conv = resolved_args.get("allowed_conversions")
        if not isinstance(conv, dict) or len(conv) == 0:
            errors.append(f"{prefix}.args.allowed_conversions 必须为非空换算字典")

    return errors


def validate_capability_bindings(
    checks: list[dict[str, Any]],
    params: dict[str, Any],
    capability_catalog: list[dict[str, Any]],
) -> list[str]:
    """Validate that every check binds strictly to a registered capability & executable args contract."""
    errors: list[str] = []
    if not isinstance(checks, list) or len(checks) == 0:
        return ["sop.checks 必须为非空列表"]
    if not isinstance(params, dict):
        return ["sop.params 必须为字典对象"]

    catalog_index = {
        (card["cap_id"], card["version"]): card for card in capability_catalog
    }
    seen_step_ids: set[str] = set()

    for idx, chk in enumerate(checks):
        prefix = f"sop.checks[{idx}]"
        if not isinstance(chk, dict):
            errors.append(f"{prefix} 必须为对象")
            continue

        extra_keys = sorted(set(chk.keys()) - _ALLOWED_CHECK_KEYS)
        if extra_keys:
            errors.append(
                f"{prefix} 包含执行器不支持的额外字段: {extra_keys}（禁止静默忽略，请移除或改用受支持字段）"
            )

        step_id = chk.get("step_id")
        if not isinstance(step_id, str) or not step_id.strip():
            errors.append(f"{prefix}.step_id 必须为非空字符串")
        elif step_id in seen_step_ids:
            errors.append(f"{prefix}.step_id 重复: '{step_id}'")
        else:
            seen_step_ids.add(step_id)

        phase = chk.get("phase")
        if phase not in ("special_conflict", "compliance"):
            errors.append(f"{prefix}.phase 必须为 'special_conflict' 或 'compliance'，实际为 {phase!r}")

        if "condition" in chk and chk["condition"] is not None:
            errors.extend(
                _validate_expr_ast(
                    chk["condition"],
                    f"{prefix}.condition",
                    require_official_metadata=True,
                    allow_facts=True,
                )
            )

        cap_id = chk.get("cap_id")
        cap_version = chk.get("cap_version")
        if cap_id in _DISALLOWED_CHECK_CAPS:
            errors.append(f"{prefix}.cap_id='{cap_id}' 为内部辅助能力，禁止直接作为 checks 检查步骤")
        elif (cap_id, cap_version) not in catalog_index:
            errors.append(
                f"{prefix} 引用了未注册的共享能力: {cap_id}@{cap_version}"
            )

        args = chk.get("args", {})
        if not isinstance(args, dict):
            errors.append(f"{prefix}.args 必须为字典对象")
        else:
            missing_params = False
            for ref_key in _collect_param_refs(args):
                if ref_key not in params:
                    missing_params = True
                    errors.append(
                        f"{prefix}.args 引用了未在 sop.params 中定义的参数: '$params.{ref_key}'"
                    )
            for mref in _collect_metadata_refs(args):
                ok_m, m_msg = _is_valid_official_metadata_path(mref)
                if not ok_m and m_msg:
                    errors.append(f"{prefix}.args 中的 $metadata.{mref} 非法: {m_msg}")

            if isinstance(cap_id, str) and not missing_params and cap_id not in _DISALLOWED_CHECK_CAPS:
                resolved_preview = _resolve_params_preview(args, params)
                errors.extend(_validate_resolved_check_contract(cap_id, resolved_preview, prefix))

        on_fail = chk.get("on_fail")
        if on_fail not in ("reject", "ambiguous"):
            errors.append(f"{prefix}.on_fail 必须为 'reject' 或 'ambiguous'，实际为 {on_fail!r}")

        if "on_unknown" in chk and chk["on_unknown"] not in ("ambiguous", "reject", "pass"):
            errors.append(
                f"{prefix}.on_unknown 必须为 'ambiguous'/'reject'/'pass'，实际为 {chk['on_unknown']!r}"
            )

    return errors


def _validate_decision_order(
    decision_order: Any,
    checks: list[dict[str, Any]],
    rule_text: str,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(decision_order, list) or len(decision_order) < 4:
        return ["sop.decision_order 必须为包含标准优先级阶段的列表"]

    required_order = [
        "applicability",
        "special_conflict_or_clarification",
        "proven_non_compliance_reject",
        "decisive_unknown_ambiguous",
        "all_passed_pass",
    ]
    positions: dict[str, int] = {}
    for stage in required_order:
        if stage not in decision_order:
            errors.append(f"sop.decision_order 缺少必要阶段: '{stage}'")
        else:
            positions[stage] = decision_order.index(stage)

    if len(positions) == len(required_order):
        for prev_stage, next_stage in zip(required_order, required_order[1:]):
            if positions[prev_stage] >= positions[next_stage]:
                errors.append(
                    f"sop.decision_order 顺序错误: '{prev_stage}' 必须排在 '{next_stage}' 之前"
                )

    norm_rule = _norm_ws(rule_text)
    if "优先判为ambiguous" in norm_rule or "先检查第5项定义的冲突" in norm_rule:
        has_special_conflict = any(
            isinstance(c, dict) and c.get("phase") == "special_conflict"
            for c in checks
        )
        if not has_special_conflict:
            errors.append(
                "规则原文规定特别冲突优先判为 ambiguous，sop.checks 中必须至少包含一条 phase='special_conflict' 的冲突检查步骤"
            )

    return errors


def _collect_referenced_fields(obj: Any) -> set[str]:
    fields: set[str] = set()
    if isinstance(obj, dict):
        if isinstance(obj.get("field"), str):
            fields.add(obj["field"].split(".")[-1])
        for k, v in obj.items():
            if isinstance(k, str):
                fields.add(k)
            fields.update(_collect_referenced_fields(v))
    elif isinstance(obj, list):
        for item in obj:
            fields.update(_collect_referenced_fields(item))
    elif isinstance(obj, str):
        for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", obj):
            fields.add(token)
    return fields


def validate_sop_artifact(
    payload: dict[str, Any],
    rule_packet: dict[str, Any],
    general_text: str,
    supplement_text: str,
    capability_catalog: list[dict[str, Any]],
) -> list[str]:
    """Run all deterministic static gatekeeper checks on a compiled SOP payload."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["编译输出顶层必须为 JSON 对象"]

    if payload.get("template_only") is True:
        errors.append("编译产物严禁包含 template_only=true")

    sop = payload.get("sop")
    if not isinstance(sop, dict):
        return errors + ["缺少顶层字段 'sop' 或其类型不是对象"]

    # 1. Required SOP keys
    for key in _REQUIRED_SOP_KEYS:
        if key not in sop:
            errors.append(f"sop 缺少必填字段: '{key}'")

    # 2. Strict separation between SOP and build_policy (B-SOP-06)
    leaked_keys = sorted(set(sop.keys()) & _FORBIDDEN_POLICY_KEYS_IN_SOP)
    if leaked_keys:
        errors.append(
            f"sop 违反建设 Policy 分离原则（B-SOP-06），禁止包含工程治理字段: {leaked_keys}"
        )

    # Validate applicability AST strictly against official metadata dictionary & declared required_metadata
    req_meta_raw = rule_packet.get("required_metadata")
    allowed_meta_fields: set[str] | None = None
    if isinstance(req_meta_raw, list):
        cleaned_req = {str(x).strip() for x in req_meta_raw if isinstance(x, str) and x.strip()}
        if cleaned_req:
            allowed_meta_fields = cleaned_req | {"review_date"}
    if "applicability" in sop:
        errors.extend(
            _validate_expr_ast(
                sop["applicability"],
                "sop.applicability",
                require_official_metadata=True,
                allow_facts=False,
                allowed_metadata_fields=allowed_meta_fields,
            )
        )
        # Guard against adding scenario.has_outer_package when rule_text does not declare an outer-package scope condition
        app_str = json.dumps(sop["applicability"], ensure_ascii=False)
        if "scenario.has_outer_package" in app_str and "有外包装" not in _norm_ws(str(rule_packet.get("rule_text", ""))):
            errors.append(
                "sop.applicability 引用了 scenario.has_outer_package，但规则原文未声明“有外包装”适用范围前提，请改用 always_true"
            )

    # Validate label_conditions structure
    lc = sop.get("label_conditions")
    if not isinstance(lc, dict) or not all(
        isinstance(lc.get(k), list) and len(lc[k]) > 0 for k in ("pass", "reject", "ambiguous")
    ):
        errors.append("sop.label_conditions 必须包含非空的 pass、reject、ambiguous 条件列表")

    # 3. Source quotes validation
    rule_text = str(rule_packet.get("rule_text", ""))
    errors.extend(
        validate_source_quotes(
            payload.get("source_quotes", []),
            rule_text,
            general_text,
            supplement_text,
        )
    )

    checks = sop.get("checks", [])
    norm_all = _norm_ws(rule_text) + "\n" + _norm_ws(general_text) + "\n" + _norm_ws(supplement_text)
    if isinstance(checks, list):
        for idx, chk in enumerate(checks):
            if isinstance(chk, dict) and "source_quote" in chk:
                sq = chk["source_quote"]
                if not isinstance(sq, str) or not sq.strip():
                    errors.append(f"sop.checks[{idx}].source_quote 不能为空")
                elif _norm_ws(sq) not in norm_all:
                    errors.append(
                        f"sop.checks[{idx}].source_quote 不是原文精确子串: {sq!r}"
                    )

    # 4. Capability & strict contract bindings
    errors.extend(
        validate_capability_bindings(
            checks,
            sop.get("params", {}),
            capability_catalog,
        )
    )
    # Guard against hallucinating `unique_nonempty` when rule_text has no uniqueness/serial semantics
    if isinstance(checks, list):
        norm_rule_unique = _norm_ws(rule_text)
        _unique_hints = ("唯一", "不重复", "互不相同", "各不相同", "序列号", "流水号", "单件编号", "去重")
        for idx, chk in enumerate(checks):
            if (
                isinstance(chk, dict)
                and chk.get("cap_id") == "cap.cross_source_match"
                and isinstance(chk.get("args"), dict)
                and chk["args"].get("mode") == "unique_nonempty"
                and not any(h in norm_rule_unique for h in _unique_hints)
            ):
                errors.append(
                    f"sop.checks[{idx}] 使用了 mode='unique_nonempty'（用于序列号唯一性），但当前规则原文未要求唯一性/序列号检查，请移除冗余步骤或改用对应模式"
                )

    # 5. Decision order & conflict-first priority
    errors.extend(
        _validate_decision_order(
            sop.get("decision_order"),
            checks if isinstance(checks, list) else [],
            rule_text,
        )
    )

    # 6. Required metadata coverage check
    req_meta = rule_packet.get("required_metadata", [])
    if isinstance(req_meta, list) and req_meta:
        referenced = _collect_referenced_fields(
            {
                "applicability": sop.get("applicability"),
                "checks": sop.get("checks"),
                "facts_to_check": sop.get("facts_to_check"),
                "params": sop.get("params"),
            }
        )
        missing_meta = [f for f in req_meta if f not in referenced]
        if missing_meta:
            errors.append(
                f"规则声明的 required_metadata 未在 sop.applicability/checks/facts_to_check 中消费: {missing_meta}"
            )

    # 7. Clarification branches validation (A-REUSE-03)
    errors.extend(validate_clarification_branches(sop, rule_packet))

    return errors


def extract_runtime_dependencies(
    sop_payload: dict[str, Any],
    capability_catalog: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Scan sop.applicability, sop.checks, and baseline evidence/text capabilities
    to produce a deterministic deduplicated runtime dependency list.
    """
    catalog_index = {
        (card["cap_id"], card["version"]): card for card in capability_catalog
    }
    used_keys: set[tuple[str, str]] = {
        ("cap.applicability_eval", "1.0.0"),
        ("cap.evidence_builder", "1.0.0"),
    }

    for chk in sop_payload.get("checks", []):
        if isinstance(chk, dict):
            cid = chk.get("cap_id")
            ver = chk.get("cap_version")
            if isinstance(cid, str) and isinstance(ver, str):
                used_keys.add((cid, ver))

    for norm_item in sop_payload.get("normalization", []):
        if isinstance(norm_item, str):
            for m in re.finditer(r"(cap\.[a-z_]+)@(\d+\.\d+\.\d+)", norm_item):
                key = (m.group(1), m.group(2))
                if key in catalog_index:
                    used_keys.add(key)

    deps: list[dict[str, str]] = []
    for key in sorted(used_keys):
        if key not in catalog_index:
            raise KeyError(f"无法解析运行依赖能力: {key[0]}@{key[1]}")
        card = catalog_index[key]
        deps.append(
            {
                "cap_id": card["cap_id"],
                "version": card["version"],
                "code_sha256": card["code_sha256"],
            }
        )
    return deps
