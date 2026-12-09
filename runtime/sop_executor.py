"""Module 5: Rule-agnostic deterministic SOP execution engine (zero rule_id hardcoding).

Dynamically executes any CompiledRuleArtifact.sop:
1. Resolve $params.<key> references (raises SopExecutionError if dangling)
2. Evaluate sop.clarifications gates -> immediate ambiguous if triggered
3. Execute phase='special_conflict' checks -> immediate ambiguous if conflict
4. Execute phase='compliance' checks -> reject > ambiguous > pass precedence
"""

from __future__ import annotations

import copy
import re
from typing import Any, Callable

from engine.capabilities.cross_source import detect_valid_conflicts
from engine.capabilities.date_ops import (
    check_date_in_closed_interval,
    check_date_plus_days,
    check_withdrawal_boundary,
)
from runtime.exceptions import ArtifactBindingError, SopExecutionError

_PARAM_REF_RE = re.compile(r"^\$params\.([A-Za-z_][A-Za-z0-9_]*)$")
_STEP_REF_RE = re.compile(r"^\$step\.([A-Za-z0-9_\-]+)\.result$")


def _resolve_step_refs(obj: Any, step_results: dict[str, Any]) -> Any:
    if isinstance(obj, str):
        m = _STEP_REF_RE.match(obj.strip())
        if m and m.group(1) in step_results:
            return step_results[m.group(1)]
        return obj
    if isinstance(obj, dict):
        return {k: _resolve_step_refs(v, step_results) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_step_refs(item, step_results) for item in obj]
    return obj


def _deep_merge_inputs(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge bound inputs into resolved SOP args without clobbering $step refs with None."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge_inputs(out[k], v)
        elif (
            k in out
            and isinstance(out[k], str)
            and _STEP_REF_RE.match(out[k].strip())
            and (v is None or (isinstance(v, str) and not v.strip()))
        ):
            # Keep compiled $step.<id>.result reference instead of None placeholder from Fact-Binder
            continue
        else:
            out[k] = copy.deepcopy(v)
    return out


def resolve_param_refs(
    args: Any,
    params: dict[str, Any],
    rule_key: str,
    step_id: str,
    cap_ref: str,
    artifact_sha256: str | None = None,
) -> Any:
    """Recursively replace '$params.<key>' with sop['params'][key]. Raises SopExecutionError if missing."""
    if isinstance(args, str):
        m = _PARAM_REF_RE.match(args.strip())
        if m:
            key = m.group(1)
            if key not in params:
                raise SopExecutionError(
                    f"步骤 {step_id} 引用了未定义参数 '$params.{key}'",
                    error_code="ERR_SOP_EXEC_DANGLING_PARAM_REF",
                    upstream_ref={
                        "rule_key": rule_key,
                        "artifact_sha256": artifact_sha256,
                        "step_id": step_id,
                        "cap_ref": cap_ref,
                    },
                )
            return copy.deepcopy(params[key])
        return args
    if isinstance(args, dict):
        return {
            k: resolve_param_refs(v, params, rule_key, step_id, cap_ref, artifact_sha256)
            for k, v in args.items()
        }
    if isinstance(args, list):
        return [
            resolve_param_refs(item, params, rule_key, step_id, cap_ref, artifact_sha256)
            for item in args
        ]
    return args


def evaluate_clarification_gates(
    sop: dict[str, Any],
    metadata: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> dict[str, Any] | None:
    """Scan sop.clarifications and return an immediate ambiguous RuleVerdict if any gate triggers."""
    clarifications = sop.get("clarifications", [])
    if not clarifications:
        return None

    eval_app = capability_resolver("cap.applicability_eval", "1.0.0")
    merged_ctx: dict[str, Any] = dict(metadata)
    if fact_graph is not None:
        merged_ctx["facts"] = fact_graph.get("clarification_facts", {})
        # Also expose flat convenience keys from clarification_facts
        for k, v in fact_graph.get("clarification_facts", {}).items():
            if k not in merged_ctx:
                merged_ctx[k] = v

    for clr in clarifications:
        if not isinstance(clr, dict):
            continue
        cid = str(clr.get("clarification_id") or "")
        trigger = clr.get("trigger_condition")
        triggered = False
        clr_facts = (fact_graph or {}).get("clarification_facts", {})
        if isinstance(trigger, dict):
            try:
                status, _ = eval_app(trigger, merged_ctx)
                if status == "applicable":
                    triggered = True
                elif status == "unknown" and cid and f"trigger_{cid}" in clr_facts:
                    triggered = bool(clr_facts[f"trigger_{cid}"])
            except ValueError:
                # Fallback for custom compiled trigger operator names via Fact-Binder boolean flag
                if cid and f"trigger_{cid}" in clr_facts:
                    triggered = bool(clr_facts[f"trigger_{cid}"])
        elif cid and f"trigger_{cid}" in clr_facts:
            triggered = bool(clr_facts[f"trigger_{cid}"])
        if triggered:
            return {
                "label": "ambiguous",
                "applicability": "applicable",
                "reason_code": str(clr.get("reason_code") or "rule_semantic_gap_clarification"),
                "reason_summary": str(clr.get("message") or "触发规则语义缺口澄清分支"),
                "decided_phase": "clarification",
                "triggered_clarification_id": clr.get("clarification_id"),
                "matched_source_quotes": list(clr.get("source_quotes", [])),
                "used_capabilities": ["cap.applicability_eval@1.0.0"],
                "decisive_fact_refs": list(
                    (fact_graph or {}).get("clarification_evidence_refs", [])
                ),
            }
    return None


def _invoke_capability(
    cap_id: str,
    cap_fn: Callable[..., Any],
    inputs: dict[str, Any],
    evidence: list[dict[str, Any]],
    review_date: str,
    rule_key: str,
    art_sha: str,
    step_id: str,
    cap_ref: str,
    source_quote: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch bound inputs cleanly to the exact deterministic Python capability signature."""
    try:
        if cap_id == "cap.applicability_eval":
            expr = inputs.get("expr")
            meta = inputs.get("metadata") if isinstance(inputs.get("metadata"), dict) else {}
            st, missing = cap_fn(expr, meta)
            if st == "applicable":
                return {"status": "pass", "reason_code": "condition_satisfied", "reason": "条件求值满足", "evidence": evidence, "capability_ref": cap_ref}
            if st == "not_applicable":
                return {"status": "reject", "reason_code": "condition_not_satisfied", "reason": "条件求值不满足", "evidence": evidence, "capability_ref": cap_ref}
            return {"status": "ambiguous", "reason_code": "condition_unknown", "reason": f"条件求值缺少字段: {missing}", "evidence": evidence, "capability_ref": cap_ref}

        if cap_id == "cap.model_norm":
            actual_val = inputs.get("actual")
            declared_val = inputs.get("declared")
            actual_unread = bool(inputs.get("actual_unreadable", False))
            reject_wc = bool(inputs.get("reject_wildcard", True))
            meta_declared = (metadata or {}).get("declared_model")
            q_lower = str(source_quote or "").lower()
            requires_declared_cmp = any(
                kw in q_lower for kw in ("申报", "declared", "一致", "匹配", "包含", "equal", "match")
            )
            if (
                (declared_val is None or (isinstance(declared_val, str) and not declared_val.strip()))
                and not (isinstance(meta_declared, str) and meta_declared.strip())
                and not requires_declared_cmp
            ):
                # Presence-only carrier model check (rule requires valid visible model on target carrier, no declared comparison)
                res = cap_fn(
                    actual=actual_val,
                    declared=actual_val,
                    reject_wildcard=reject_wc,
                    evidence=evidence,
                    actual_unreadable=actual_unread,
                )
                if res.get("status") == "pass":
                    return {
                        "status": "pass",
                        "reason_code": "model_present_ok",
                        "reason": f"目标载体上已清晰展示有效型号: {actual_val}",
                        "evidence": evidence,
                        "capability_ref": cap_ref,
                    }
                return res
            return cap_fn(
                actual=actual_val,
                declared=declared_val,
                reject_wildcard=reject_wc,
                evidence=evidence,
                actual_unreadable=actual_unread,
            )

        if cap_id == "cap.date_interval":
            mode = str(inputs.get("mode", "closed_interval"))
            target_date = inputs.get("target_date") or review_date
            if mode == "plus_days":
                return check_date_plus_days(
                    target_date=target_date,
                    base_date=inputs.get("base_date") or inputs.get("start_date"),
                    max_days=int(inputs["max_days"]),
                    evidence=evidence,
                )
            if mode == "withdrawal_boundary":
                return check_withdrawal_boundary(
                    review_date=target_date,
                    withdrawal_date=inputs.get("withdrawal_date"),
                    issue_date=inputs.get("issue_date"),
                    start_date=inputs.get("start_date"),
                    end_date=inputs.get("end_date"),
                    evidence=evidence,
                )
            return check_date_in_closed_interval(
                target_date=target_date,
                start_date=inputs.get("start_date"),
                end_date=inputs.get("end_date"),
                evidence=evidence,
            )

        if cap_id == "cap.pattern_format":
            return cap_fn(
                raw=inputs.get("raw"),
                pattern=str(inputs["pattern"]),
                require_exact_case=bool(inputs.get("require_exact_case", True)),
                date_prefix_fmt=inputs.get("date_prefix_fmt"),
                evidence=evidence,
            )

        if cap_id == "cap.fixed_phrase":
            return cap_fn(
                texts=list(inputs.get("texts", [])),
                required=inputs.get("required"),
                forbidden_pairs=inputs.get("forbidden_pairs"),
                ordered_steps=inputs.get("ordered_steps"),
                allow_line_break=bool(inputs.get("allow_line_break", False)),
                case_sensitive=bool(inputs.get("case_sensitive", True)),
                evidence=evidence,
            )

        if cap_id == "cap.carrier_threshold":
            return cap_fn(
                size_mm=inputs.get("size_mm"),
                threshold_mm=inputs["threshold_mm"],
                on_outer_package=bool(inputs.get("on_outer_package", False)),
                on_attached_tag=bool(inputs.get("on_attached_tag", False)),
                tag_connected=inputs.get("tag_connected"),
                evidence=evidence,
            )

        if cap_id == "cap.spatial_visual":
            return cap_fn(
                visual_facts=dict(inputs.get("visual_facts", {})),
                mode=str(inputs["mode"]),
                params=inputs.get("params") or {k: v for k, v in inputs.items() if k not in ("mode", "visual_facts")},
                evidence=evidence,
            )

        if cap_id == "cap.cross_source_match":
            mode = str(inputs.get("mode", "all_equal"))
            sources = inputs.get("sources")
            if not isinstance(sources, dict):
                sources = {k: v for k, v in inputs.items() if k not in ("mode", "params")}
            else:
                sources = dict(sources)
            if mode == "all_equal" and "values" not in sources:
                list_vals = [v for v in sources.values() if isinstance(v, list)]
                if len(list_vals) == 1:
                    sources["values"] = list_vals[0]
                else:
                    scalar_vals = [v for v in sources.values() if not isinstance(v, (dict, list))]
                    if len(scalar_vals) >= 2:
                        sources["values"] = scalar_vals
            elif mode == "member_in_list":
                if "target_model" not in sources:
                    for alias in ("item", "target", "actual", "model"):
                        if alias in sources:
                            sources["target_model"] = sources[alias]
                            break
                if "covered_models" not in sources:
                    for alias in ("list", "candidates", "models", "covered"):
                        if alias in sources:
                            sources["covered_models"] = sources[alias]
                            break
            params = inputs.get("params") or {k: v for k, v in inputs.items() if k not in ("mode", "sources")}
            if mode == "detect_valid_conflicts":
                return detect_valid_conflicts(
                    records=list(sources.get("records", [])),
                    group_key=str(params.get("group_key", "*")),
                    compare_fields=list(params.get("compare_fields", [])),
                    evidence=evidence,
                )
            return cap_fn(sources=sources, mode=mode, params=params, evidence=evidence)

        if cap_id == "cap.numeric_relation":
            vals = dict(inputs.get("values", {}))
            for key_name in ("a", "b"):
                if key_name not in vals and key_name in inputs:
                    vals[key_name] = inputs[key_name]
            if "a" not in vals or "b" not in vals:
                for k1, k2 in (("value1", "value2"), ("val1", "val2"), ("v1", "v2"), ("left", "right")):
                    if k1 in vals and k2 in vals:
                        vals["a"] = vals[k1]
                        vals["b"] = vals[k2]
                        break
            op = str(inputs["operator"])
            if op == "le_positive" and "value" in vals and "a" not in vals:
                vals = {"a": vals["value"], "b": vals["value"]}
            cfg = dict(inputs.get("params") or {})
            if op == "relative_tolerance" and "max_rel_diff" not in cfg:
                for alias in ("max_relative_diff", "tolerance"):
                    if alias in cfg and cfg[alias] is not None:
                        cfg["max_rel_diff"] = cfg[alias]
                        break
                    if alias in inputs and inputs[alias] is not None:
                        cfg["max_rel_diff"] = inputs[alias]
                        break
                if "max_rel_diff" not in cfg and inputs.get("max_rel_diff") is not None:
                    cfg["max_rel_diff"] = inputs["max_rel_diff"]
            return cap_fn(
                values=vals,
                operator=op,
                params=cfg,
                evidence=evidence,
            )

        if cap_id == "cap.unit_convert":
            raw_val = inputs.get("value")
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                return {
                    "status": "ambiguous",
                    "reason_code": "unit_convert_value_missing",
                    "reason": "待换算数值缺失或不可读",
                    "evidence": evidence,
                    "capability_ref": cap_ref,
                }
            src_u = str(inputs.get("from_unit") or "").strip()
            dst_u = str(inputs.get("to_unit") or "").strip()
            if isinstance(raw_val, str) and src_u:
                cleaned_v = raw_val.strip()
                if cleaned_v.lower().endswith(src_u.lower()):
                    cleaned_v = cleaned_v[: len(cleaned_v) - len(src_u)].strip()
                raw_val = cleaned_v

            raw_conv = inputs.get("allowed_conversions") or {}
            norm_conv: dict[tuple[str, str], str] = {}
            if isinstance(raw_conv, dict):
                for k, v in raw_conv.items():
                    if isinstance(k, tuple) and len(k) == 2:
                        norm_conv[(str(k[0]).strip(), str(k[1]).strip())] = str(v)
                    elif isinstance(k, str):
                        for sep in ("->", ":", "_to_", "/", ","):
                            if sep in k:
                                p1, p2 = k.split(sep, 1)
                                norm_conv[(p1.strip(), p2.strip())] = str(v)
                                break
            converted = cap_fn(
                value=raw_val,
                from_unit=src_u,
                to_unit=dst_u,
                allowed_conversions=norm_conv,
            )
            if converted is None:
                return {
                    "status": "reject",
                    "reason_code": "unit_conversion_rejected",
                    "reason": f"单位换算失败或不在允许换算表中: {src_u} -> {dst_u}",
                    "evidence": evidence,
                    "capability_ref": cap_ref,
                }
            return {
                "status": "pass",
                "reason_code": "unit_conversion_ok",
                "reason": f"单位换算成功: {converted} {dst_u}",
                "result": str(converted),
                "evidence": evidence,
                "capability_ref": cap_ref,
            }

        raise SopExecutionError(
            f"未知或不可直接作为检查步骤的能力: {cap_id}",
            error_code="ERR_SOP_EXEC_UNSUPPORTED_CAP",
            upstream_ref={
                "rule_key": rule_key,
                "artifact_sha256": art_sha,
                "step_id": step_id,
                "cap_ref": cap_ref,
            },
        )
    except SopExecutionError:
        raise
    except Exception as exc:
        raise SopExecutionError(
            f"步骤 {step_id} 调用能力 {cap_ref} 参数或执行失败: {exc}",
            error_code="ERR_SOP_EXEC_CAP_INVOCATION_FAILED",
            upstream_ref={
                "rule_key": rule_key,
                "artifact_sha256": art_sha,
                "step_id": step_id,
                "cap_ref": cap_ref,
            },
        ) from exc


def execute_check_phase(
    checks: list[dict[str, Any]],
    phase: str,
    sop: dict[str, Any],
    task_ctx: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> list[dict[str, Any]]:
    """Execute all check steps belonging to a given phase ('special_conflict' or 'compliance')."""
    rule_key = task_ctx["rule_key"]
    art_sha = task_ctx["artifact_sha256"]
    sop_params = sop.get("params", {})
    bound_steps = (fact_graph or {}).get("bound_steps", {})
    outcomes: list[dict[str, Any]] = []
    step_results: dict[str, Any] = {}

    for chk in checks:
        if not isinstance(chk, dict) or chk.get("phase") != phase:
            continue
        step_id = str(chk.get("step_id", "unnamed_step"))
        cap_id = str(chk["cap_id"])
        cap_ver = str(chk["cap_version"])
        cap_ref = f"{cap_id}@{cap_ver}"

        try:
            cap_fn = capability_resolver(cap_id, cap_ver)
        except KeyError as exc:
            raise ArtifactBindingError(
                f"步骤 {step_id} 依赖的能力未注册: {cap_ref}",
                error_code="ERR_ARTIFACT_CAP_MISSING",
                stage="infer.module_5_sop_executor",
                upstream_ref={
                    "rule_key": rule_key,
                    "artifact_sha256": art_sha,
                    "step_id": step_id,
                    "cap_ref": cap_ref,
                },
            ) from exc

        resolved_args = resolve_param_refs(
            chk.get("args", {}),
            sop_params,
            rule_key=rule_key,
            step_id=step_id,
            cap_ref=cap_ref,
            artifact_sha256=art_sha,
        )

        # Merge resolved SOP args with Fact-Binder bound step inputs (bound inputs override $facts.* placeholders)
        step_binding = bound_steps.get(step_id, {})
        merged_inputs: dict[str, Any] = {}
        if isinstance(resolved_args, dict):
            for k, v in resolved_args.items():
                if isinstance(v, str) and v.startswith("$metadata."):
                    mfield = v[len("$metadata.") :]
                    merged_inputs[k] = (
                        task_ctx["review_date"]
                        if mfield == "review_date"
                        else task_ctx["metadata"].get(mfield)
                    )
                elif isinstance(v, str) and v.startswith("$facts."):
                    # Wait for bound_inputs to supply concrete value
                    continue
                else:
                    merged_inputs[k] = v

        bound_inputs = step_binding.get("inputs", {})
        if isinstance(bound_inputs, dict):
            merged_inputs = _deep_merge_inputs(merged_inputs, bound_inputs)
        merged_inputs = _resolve_step_refs(merged_inputs, step_results)

        step_evidence = list(step_binding.get("evidence_refs", []))
        is_pair_map = cap_id == "cap.cross_source_match" and str(merged_inputs.get("mode", "")) == "pair_map_exact"
        is_app_eval = cap_id == "cap.applicability_eval" and isinstance(merged_inputs.get("expr"), dict)
        # Universal unreadable propagation: occluded/unreadable field -> ambiguous (not missing/reject),
        # EXCEPT pair_map_exact (confirmed mismatch overrides partial unreadability)
        # and cap.applicability_eval (explicitly evaluates occlusion/supplement conditions).
        if bool(step_binding.get("is_unreadable", False)) and not is_app_eval:
            if is_pair_map:
                p_dict = dict(merged_inputs.get("params") or {})
                p_dict["has_unreadable"] = True
                merged_inputs["params"] = p_dict
            else:
                outcomes.append(
                    {
                        "status": "ambiguous",
                        "reason_code": "field_unreadable",
                        "reason": str(step_binding.get("unreadable_reason") or f"步骤 {step_id} 所需目标字段被遮挡或不可读"),
                        "evidence": step_evidence,
                        "capability_ref": cap_ref,
                        "step_id": step_id,
                        "source_quote": chk.get("source_quote", ""),
                    }
                )
                continue

        # Universal mathematical truth for special_conflict: <=1 valid item cannot conflict with itself
        if phase == "special_conflict" and cap_id == "cap.cross_source_match":
            src = merged_inputs.get("sources") if isinstance(merged_inputs.get("sources"), dict) else {}
            if merged_inputs.get("mode") == "all_equal" and "values" not in src and src:
                list_vals = [v for v in src.values() if isinstance(v, list)]
                if len(list_vals) == 1:
                    src = dict(src)
                    src["values"] = list_vals[0]
                    merged_inputs["sources"] = src
            if merged_inputs.get("mode") == "all_equal" and isinstance(src.get("values"), list) and len(src["values"]) <= 1:
                outcomes.append(
                    {
                        "status": "pass",
                        "reason_code": "no_valid_conflict",
                        "reason": "有效未作废记录至多 1 份，不存在同组材料冲突",
                        "evidence": step_evidence,
                        "capability_ref": cap_ref,
                        "step_id": step_id,
                        "source_quote": chk.get("source_quote", ""),
                    }
                )
                continue
            if (
                merged_inputs.get("mode") == "pair_map_exact"
                and not src.get("declared_pairs")
                and isinstance(src.get("actual_pairs"), dict)
                and len(src["actual_pairs"]) <= 1
                and all(not isinstance(v, list) or len({str(x) for x in v}) <= 1 for v in src["actual_pairs"].values())
            ):
                outcomes.append(
                    {
                        "status": "pass",
                        "reason_code": "no_valid_conflict",
                        "reason": "有效未作废配对记录至多 1 份，不存在同组冲突",
                        "evidence": step_evidence,
                        "capability_ref": cap_ref,
                        "step_id": step_id,
                        "source_quote": chk.get("source_quote", ""),
                    }
                )
                continue

        outcome = _invoke_capability(
            cap_id=cap_id,
            cap_fn=cap_fn,
            inputs=merged_inputs,
            evidence=step_evidence,
            review_date=task_ctx["review_date"],
            rule_key=rule_key,
            art_sha=art_sha,
            step_id=step_id,
            cap_ref=cap_ref,
            source_quote=str(chk.get("source_quote", "")),
            metadata=task_ctx.get("metadata"),
        )
        if "result" in outcome:
            step_results[step_id] = outcome["result"]
        outcome["step_id"] = step_id
        outcome["source_quote"] = chk.get("source_quote", "")
        outcomes.append(outcome)

    return outcomes


def execute_rule_sop(
    task_ctx: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> dict[str, Any]:
    """Execute full rule SOP precedence tree and return Tray 4 RuleVerdict."""
    sop = task_ctx["compiled_rule"]["sop"]
    checks = sop.get("checks", [])

    # Stage 1: Dynamic clarification gates (semantic gap rules)
    clr_verdict = evaluate_clarification_gates(
        sop=sop,
        metadata=task_ctx["metadata"],
        fact_graph=fact_graph,
        capability_resolver=capability_resolver,
    )
    if clr_verdict is not None:
        return clr_verdict

    # Stage 2: Special conflict checks (conflict -> immediate ambiguous priority)
    conflict_outcomes = execute_check_phase(
        checks=checks,
        phase="special_conflict",
        sop=sop,
        task_ctx=task_ctx,
        fact_graph=fact_graph,
        capability_resolver=capability_resolver,
    )
    for out in conflict_outcomes:
        if out["status"] == "ambiguous":
            return {
                "label": "ambiguous",
                "applicability": "applicable",
                "reason_code": out["reason_code"],
                "reason_summary": out["reason"],
                "decided_phase": "special_conflict",
                "triggered_clarification_id": None,
                "matched_source_quotes": [q for q in [out.get("source_quote")] if q],
                "used_capabilities": [out["capability_ref"]],
                "decisive_fact_refs": list(out.get("evidence", [])),
            }

    # Stage 3: Regular compliance checks
    comp_outcomes = execute_check_phase(
        checks=checks,
        phase="compliance",
        sop=sop,
        task_ctx=task_ctx,
        fact_graph=fact_graph,
        capability_resolver=capability_resolver,
    )

    all_outcomes = conflict_outcomes + comp_outcomes
    used_caps = sorted({o["capability_ref"] for o in all_outcomes if o.get("capability_ref")})

    # Stage 4: Unified precedence closeout (reject > ambiguous > pass)
    rejects = [o for o in comp_outcomes if o["status"] == "reject"]
    if rejects:
        first = rejects[0]
        quotes = [o["source_quote"] for o in rejects if o.get("source_quote")]
        refs = [ref for o in rejects for ref in o.get("evidence", [])]
        return {
            "label": "reject",
            "applicability": "applicable",
            "reason_code": first["reason_code"],
            "reason_summary": "；".join(o["reason"] for o in rejects[:3]),
            "decided_phase": "compliance_reject",
            "triggered_clarification_id": None,
            "matched_source_quotes": quotes,
            "used_capabilities": used_caps,
            "decisive_fact_refs": refs,
        }

    ambiguous_list = [o for o in comp_outcomes if o["status"] == "ambiguous"]
    if ambiguous_list:
        first = ambiguous_list[0]
        quotes = [o["source_quote"] for o in ambiguous_list if o.get("source_quote")]
        refs = [ref for o in ambiguous_list for ref in o.get("evidence", [])]
        return {
            "label": "ambiguous",
            "applicability": "applicable",
            "reason_code": first["reason_code"],
            "reason_summary": "；".join(o["reason"] for o in ambiguous_list[:3]),
            "decided_phase": "compliance_ambiguous",
            "triggered_clarification_id": None,
            "matched_source_quotes": quotes,
            "used_capabilities": used_caps,
            "decisive_fact_refs": refs,
        }

    # All passed
    quotes = [o["source_quote"] for o in comp_outcomes if o.get("source_quote")]
    refs = [ref for o in all_outcomes for ref in o.get("evidence", [])]
    return {
        "label": "pass",
        "applicability": "applicable",
        "reason_code": "all_checks_passed",
        "reason_summary": f"规则 {task_ctx['rule_key']} 全部 {len(comp_outcomes)} 项合规检查均已满足",
        "decided_phase": "all_passed",
        "triggered_clarification_id": None,
        "matched_source_quotes": quotes,
        "used_capabilities": used_caps,
        "decisive_fact_refs": refs,
    }
