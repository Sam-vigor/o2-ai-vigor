"""Deterministic static validator (gatekeeper) for compiled SOP artifacts.

Enforces:
- Verbatim source_quotes traceability against rule_text / general / supplement
- Registered capability existence & $params.<key> binding consistency
- Strict separation between sop and build_policy (B-SOP-06)
- Valid decision_order priority and conflict-first phase checks
- Clarification branch integrity for semantic-gap rules (A-REUSE-03)
- Automatic runtime dependency extraction (SOP <-> runtime deps 100% match)
"""

from __future__ import annotations

import re
import unicodedata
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

_PARAM_REF_RE = re.compile(r"^\$params\.([A-Za-z_][A-Za-z0-9_]*)$")


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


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


def validate_capability_bindings(
    checks: list[dict[str, Any]],
    params: dict[str, Any],
    capability_catalog: list[dict[str, Any]],
) -> list[str]:
    """Validate that every check binds to a registered (cap_id, version) and valid $params."""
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

        cap_id = chk.get("cap_id")
        cap_version = chk.get("cap_version")
        if (cap_id, cap_version) not in catalog_index:
            errors.append(
                f"{prefix} 引用了未注册的共享能力: {cap_id}@{cap_version}"
            )

        args = chk.get("args", {})
        if not isinstance(args, dict):
            errors.append(f"{prefix}.args 必须为字典对象")
        else:
            for ref_key in _collect_param_refs(args):
                if ref_key not in params:
                    errors.append(
                        f"{prefix}.args 引用了未在 sop.params 中定义的参数: '$params.{ref_key}'"
                    )

        on_fail = chk.get("on_fail")
        if on_fail not in ("reject", "ambiguous"):
            errors.append(f"{prefix}.on_fail 必须为 'reject' 或 'ambiguous'，实际为 {on_fail!r}")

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

    # Check explicit conflict-first clauses (e.g. B001 item 5-6)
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
        # Capture metadata field identifiers mentioned in args/expressions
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

    # Also validate per-check source_quote if present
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

    # 4. Capability & parameter bindings
    errors.extend(
        validate_capability_bindings(
            checks,
            sop.get("params", {}),
            capability_catalog,
        )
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

    # Include capabilities explicitly referenced in normalization list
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
