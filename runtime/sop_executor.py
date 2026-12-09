"""Module 5: Rule-agnostic deterministic SOP execution engine (zero rule_id hardcoding).

Dynamically executes any CompiledRuleArtifact.sop:
1. Resolve $params.<key> references (raises SopExecutionError if dangling)
2. Evaluate sop.clarifications gates -> immediate ambiguous if triggered
3. Execute phase='special_conflict' checks (respecting checks[*].condition & on_fail/on_unknown)
4. Execute phase='compliance' checks (respecting checks[*].condition & on_fail/on_unknown)
5. Strictly freeze compiled SOP constants & $metadata.* (Fact-Binder may ONLY fill $facts.* slots)
6. Invoke all capabilities exclusively via the frozen capability_resolver from loader.py
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable

from runtime.exceptions import ArtifactBindingError, SopExecutionError
from runtime.pair_evidence import occluded_pair_table_evidence

_PARAM_REF_RE = re.compile(r"^\$params\.([A-Za-z_][A-Za-z0-9_]*)$")
_STEP_REF_RE = re.compile(r"^\$step\.([A-Za-z0-9_\-]+)\.result$")

_RESERVED_CONSTANT_KEYS = {
    "threshold_mm",
    "mode",
    "operator",
    "pattern",
    "max_days",
    "required",
    "forbidden_pairs",
    "ordered_steps",
    "allowed_conversions",
    "expr",
    "reject_wildcard",
    "require_exact_case",
    "case_sensitive",
    "allow_line_break",
    "ratio",
    "expected_count",
    "max_rel_diff",
    "date_prefix_fmt",
}


def _canonical_cross_source_inputs(inputs: dict[str, Any], mode: str) -> dict[str, Any]:
    """Normalize legacy source names BEFORE freezing metadata and binding facts."""
    out = copy.deepcopy(inputs)
    src = out.get("sources")
    if not isinstance(src, dict):
        return out
    aliases = {
        "member_in_list": {
            "target_model": ("member", "item", "target", "actual", "model"),
            "covered_models": ("list", "candidates", "models", "covered"),
        },
        "pair_map_exact": {
            "actual_pairs": ("certificate", "certificate_pairs", "observed_pairs", "actual"),
            "declared_pairs": ("declared", "declared_components"),
        },
    }.get(mode, {})
    for standard, names in aliases.items():
        for name in names:
            if name in src:
                if standard not in src:
                    src[standard] = src[name]
                del src[name]
    return out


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


def _get_nested_metadata(metadata: dict[str, Any], review_date: str, field_path: str) -> Any:
    clean = field_path.strip()
    if clean == "review_date":
        return review_date
    cur: Any = metadata
    for part in clean.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return copy.deepcopy(cur)


def _bind_facts_preserving_constants(
    raw_args: Any,
    resolved_args: Any,
    bound_inputs: Any,
    task_ctx: dict[str, Any],
    blocked: list[str],
    path: str = "",
) -> Any:
    """Resolve $metadata.* and merge bound_inputs ONLY into $facts.* slots; freeze all constants."""
    if not isinstance(raw_args, dict):
        return copy.deepcopy(resolved_args)

    res_dict = resolved_args if isinstance(resolved_args, dict) else {}
    bnd_dict = bound_inputs if isinstance(bound_inputs, dict) else {}
    out: dict[str, Any] = {}

    for k, raw_v in raw_args.items():
        sub_path = f"{path}.{k}" if path else k
        res_v = res_dict.get(k)

        if isinstance(raw_v, str) and (raw_v.strip() == "$facts" or raw_v.strip().startswith("$facts.")):
            slot_name = raw_v.strip()[len("$facts.") :] if raw_v.strip().startswith("$facts.") else ""
            if k in bnd_dict and k not in _RESERVED_CONSTANT_KEYS:
                out[k] = copy.deepcopy(bnd_dict[k])
            elif slot_name and slot_name in bnd_dict and k not in _RESERVED_CONSTANT_KEYS:
                out[k] = copy.deepcopy(bnd_dict[slot_name])
            elif k == "metadata" and bnd_dict:
                # Fact-Binder occasionally emits flat fact keys instead of wrapping under `metadata`
                flat_facts = {
                    bk: copy.deepcopy(bv)
                    for bk, bv in bnd_dict.items()
                    if bk not in _RESERVED_CONSTANT_KEYS
                }
                if flat_facts:
                    out[k] = flat_facts
            elif k in bnd_dict and k in _RESERVED_CONSTANT_KEYS:
                blocked.append(f"{sub_path}: blocked binding into reserved constant key {k!r}")
            # If absent in bound_inputs, omit so capability sees None/missing rather than "$facts..."
            continue

        if isinstance(raw_v, str) and raw_v.strip().startswith("$metadata."):
            mfield = raw_v.strip()[len("$metadata.") :]
            meta_val = _get_nested_metadata(task_ctx.get("metadata") or {}, task_ctx.get("review_date", ""), mfield)
            out[k] = meta_val
            if k in bnd_dict and bnd_dict[k] is not None and bnd_dict[k] != meta_val:
                blocked.append(f"{sub_path}: blocked override of $metadata.{mfield}")
            continue

        if isinstance(raw_v, str) and raw_v.strip().startswith("$params."):
            out[k] = copy.deepcopy(res_v)
            if k in bnd_dict and bnd_dict[k] is not None and bnd_dict[k] != res_v:
                blocked.append(
                    f"{sub_path}: blocked override of frozen {raw_v.strip()} ({res_v!r} vs {bnd_dict[k]!r})"
                )
            continue

        if isinstance(raw_v, str) and _STEP_REF_RE.match(raw_v.strip()):
            out[k] = copy.deepcopy(res_v)
            continue

        if isinstance(raw_v, dict):
            if k in _RESERVED_CONSTANT_KEYS:
                out[k] = copy.deepcopy(res_v)
                if k in bnd_dict and bnd_dict[k] is not None and bnd_dict[k] != res_v:
                    blocked.append(
                        f"{sub_path}: blocked override of reserved constant dict ({res_v!r} vs {bnd_dict[k]!r})"
                    )
                continue
            sub_bound = bnd_dict.get(k) if isinstance(bnd_dict.get(k), dict) else {}
            out[k] = _bind_facts_preserving_constants(
                raw_v,
                res_v if isinstance(res_v, dict) else {},
                sub_bound,
                task_ctx,
                blocked,
                sub_path,
            )
            continue

        if isinstance(raw_v, list):
            if k in _RESERVED_CONSTANT_KEYS:
                out[k] = copy.deepcopy(res_v)
                continue
            resolved_list: list[Any] = []
            res_list = res_v if isinstance(res_v, list) else raw_v
            for idx, item in enumerate(raw_v):
                res_item = res_list[idx] if idx < len(res_list) else item
                if isinstance(item, str) and item.strip().startswith("$metadata."):
                    mfield = item.strip()[len("$metadata.") :]
                    resolved_list.append(
                        _get_nested_metadata(task_ctx.get("metadata") or {}, task_ctx.get("review_date", ""), mfield)
                    )
                elif isinstance(item, dict):
                    resolved_list.append(
                        _bind_facts_preserving_constants(
                            item,
                            res_item if isinstance(res_item, dict) else {},
                            {},
                            task_ctx,
                            blocked,
                            f"{sub_path}[{idx}]",
                        )
                    )
                else:
                    resolved_list.append(copy.deepcopy(res_item))
            out[k] = resolved_list
            continue

        # Compiled literal constant in SOP -> strictly frozen
        out[k] = copy.deepcopy(res_v)
        if k in bnd_dict and bnd_dict[k] is not None and bnd_dict[k] != res_v:
            blocked.append(
                f"{sub_path}: blocked override of compiled constant ({res_v!r} vs {bnd_dict[k]!r})"
            )

    # Extra keys from Fact-Binder that weren't in raw_args:
    # NEVER allow reserved constant keys or nested tampering; allow legacy plain observation keys only.
    for k, bv in bnd_dict.items():
        if k in raw_args:
            continue
        sub_path = f"{path}.{k}" if path else k
        if k in _RESERVED_CONSTANT_KEYS:
            blocked.append(f"{sub_path}: blocked injection of reserved constant key {k!r}")
            continue
        if isinstance(bv, dict):
            cleaned_sub = {
                sk: copy.deepcopy(sv)
                for sk, sv in bv.items()
                if sk not in _RESERVED_CONSTANT_KEYS
            }
            for sk in bv:
                if sk in _RESERVED_CONSTANT_KEYS:
                    blocked.append(f"{sub_path}.{sk}: blocked injection of reserved constant key {sk!r}")
            out[k] = cleaned_sub
        else:
            out[k] = copy.deepcopy(bv)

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


def _build_condition_context(
    metadata: dict[str, Any],
    review_date: str,
    fact_graph: dict[str, Any] | None,
) -> dict[str, Any]:
    merged_ctx: dict[str, Any] = dict(metadata or {})
    if review_date:
        merged_ctx.setdefault("review_date", review_date)
    if fact_graph is not None:
        clr_facts = fact_graph.get("clarification_facts", {})
        if isinstance(clr_facts, dict):
            merged_ctx["facts"] = clr_facts
            for k, v in clr_facts.items():
                if k not in merged_ctx:
                    merged_ctx[k] = v
    return merged_ctx


def evaluate_clarification_gates(
    sop: dict[str, Any],
    metadata: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    capability_resolver: Callable[[str, str], Callable[..., Any]],
    review_date: str = "",
    *,
    include_gap_types: set[str] | None = None,
    exclude_gap_types: set[str] | None = None,
) -> dict[str, Any] | None:
    """Scan sop.clarifications and return an immediate ambiguous RuleVerdict if any gate triggers."""
    clarifications = sop.get("clarifications", [])
    if not clarifications:
        return None

    eval_app = capability_resolver("cap.applicability_eval", "1.0.0")
    merged_ctx = _build_condition_context(metadata, review_date, fact_graph)
    clr_facts = (fact_graph or {}).get("clarification_facts", {})

    for clr in clarifications:
        if not isinstance(clr, dict):
            continue
        gap_type = str(clr.get("gap_type") or "")
        if include_gap_types is not None and gap_type not in include_gap_types:
            continue
        if exclude_gap_types is not None and gap_type in exclude_gap_types:
            continue
        cid = str(clr.get("clarification_id") or "")
        trigger = clr.get("trigger_condition")
        triggered = False
        if isinstance(trigger, dict):
            try:
                status, _ = eval_app(trigger, merged_ctx)
                if status == "applicable":
                    triggered = True
                elif status == "unknown" and cid and f"trigger_{cid}" in clr_facts:
                    triggered = bool(clr_facts[f"trigger_{cid}"])
            except ValueError:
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
    """Dispatch bound inputs exclusively via the frozen capability callable returned by capability_resolver."""
    try:
        cap_globals = getattr(cap_fn, "__globals__", {})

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
                fn_plus = cap_globals.get("check_date_plus_days")
                if not callable(fn_plus):
                    raise RuntimeError("frozen date_ops missing check_date_plus_days")
                return fn_plus(
                    target_date=target_date,
                    base_date=inputs.get("base_date") or inputs.get("start_date"),
                    max_days=int(inputs["max_days"]),
                    evidence=evidence,
                )
            if mode == "withdrawal_boundary":
                fn_wb = cap_globals.get("check_withdrawal_boundary")
                if not callable(fn_wb):
                    raise RuntimeError("frozen date_ops missing check_withdrawal_boundary")
                return fn_wb(
                    review_date=target_date,
                    withdrawal_date=inputs.get("withdrawal_date"),
                    issue_date=inputs.get("issue_date"),
                    start_date=inputs.get("start_date"),
                    end_date=inputs.get("end_date"),
                    evidence=evidence,
                )
            return cap_fn(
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
            mode = str(inputs["mode"])
            visual_facts = dict(inputs.get("visual_facts", {}))
            # Accept an unambiguous mode wrapper without inventing missing facts.
            # Some binders render the per-mode schema as {mode: {fields...}}.
            if set(visual_facts) == {mode} and isinstance(visual_facts[mode], dict):
                visual_facts = dict(visual_facts[mode])
            if mode == "no_cut_line_cross" and "cut_line" not in visual_facts:
                return {"status": "ambiguous", "reason_code": "spatial_cut_line_unobserved",
                        "reason": "未提供切线观察结果，不能视为已确认无切线", "evidence": evidence, "capability_ref": cap_ref}
            return cap_fn(
                visual_facts=visual_facts,
                mode=mode,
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
                fn_conflict = cap_globals.get("detect_valid_conflicts")
                if callable(fn_conflict):
                    return fn_conflict(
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
            op = str(inputs["operator"])
            if "a" not in vals or "b" not in vals:
                for k1, k2 in (("value1", "value2"), ("val1", "val2"), ("v1", "v2"), ("left", "right")):
                    if k1 in vals and k2 in vals:
                        vals["a"] = vals[k1]
                        vals["b"] = vals[k2]
                        break
                if ("a" not in vals or "b" not in vals) and op in ("exact_equal", "le_positive", "relative_tolerance"):
                    non_null_items = [v for v in vals.values() if v is not None]
                    if len(non_null_items) == 2:
                        vals["a"] = non_null_items[0]
                        vals["b"] = non_null_items[1]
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


def _apply_step_status_mapping(outcome: dict[str, Any], chk: dict[str, Any]) -> dict[str, Any]:
    """Apply SOP-declared on_fail / on_unknown mapping to capability outcome."""
    raw_status = outcome.get("status")
    outcome["raw_status"] = raw_status
    if raw_status == "reject":
        mapped = chk.get("on_fail")
        if mapped in ("reject", "ambiguous"):
            outcome["status"] = mapped
    elif raw_status == "ambiguous":
        mapped = chk.get("on_unknown")
        if mapped in ("ambiguous", "reject", "pass"):
            outcome["status"] = mapped
    return outcome


def execute_check_phase(
    checks: list[dict[str, Any]],
    phase: str,
    sop: dict[str, Any],
    task_ctx: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> list[dict[str, Any]]:
    """Execute all active check steps belonging to a given phase ('special_conflict' or 'compliance')."""
    rule_key = task_ctx["rule_key"]
    art_sha = task_ctx["artifact_sha256"]
    sop_params = sop.get("params", {})
    bound_steps = (fact_graph or {}).get("bound_steps", {})
    outcomes: list[dict[str, Any]] = []
    step_results: dict[str, Any] = {}
    cond_ctx = _build_condition_context(
        task_ctx.get("metadata") or {},
        task_ctx.get("review_date", ""),
        fact_graph,
    )

    for chk in checks:
        if not isinstance(chk, dict) or chk.get("phase") != phase:
            continue
        step_id = str(chk.get("step_id", "unnamed_step"))
        cap_id = str(chk["cap_id"])
        cap_ver = str(chk["cap_version"])
        cap_ref = f"{cap_id}@{cap_ver}"

        # F12: Evaluate per-check condition if present
        cond_expr = chk.get("condition")
        if isinstance(cond_expr, dict):
            eval_app = capability_resolver("cap.applicability_eval", "1.0.0")
            try:
                cond_status, cond_missing = eval_app(cond_expr, cond_ctx)
            except Exception as exc:
                raise SopExecutionError(
                    f"步骤 {step_id} condition 求值失败: {exc}",
                    error_code="ERR_SOP_EXEC_CAP_INVOCATION_FAILED",
                    upstream_ref={
                        "rule_key": rule_key,
                        "artifact_sha256": art_sha,
                        "step_id": step_id,
                        "cap_ref": "cap.applicability_eval@1.0.0",
                    },
                ) from exc
            if cond_status == "not_applicable":
                continue
            if cond_status == "unknown":
                step_binding = bound_steps.get(step_id, {})
                cond_out = {
                    "status": "ambiguous",
                    "raw_status": "ambiguous",
                    "reason_code": "step_condition_unknown",
                    "reason": f"步骤 {step_id} 条件判定缺少字段: {cond_missing}",
                    "evidence": list(step_binding.get("evidence_refs", [])),
                    "capability_ref": "cap.applicability_eval@1.0.0",
                    "step_id": step_id,
                    "source_quote": chk.get("source_quote", ""),
                }
                _apply_step_status_mapping(cond_out, chk)
                outcomes.append(cond_out)
                continue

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

        raw_args = chk.get("args", {})
        resolved_args = resolve_param_refs(
            raw_args,
            sop_params,
            rule_key=rule_key,
            step_id=step_id,
            cap_ref=cap_ref,
            artifact_sha256=art_sha,
        )

        if cap_id == "cap.cross_source_match":
            source_mode = str(resolved_args.get("mode", ""))
            raw_args = _canonical_cross_source_inputs(raw_args, source_mode)
            resolved_args = _canonical_cross_source_inputs(resolved_args, source_mode)

        # F01: Freeze SOP constants & $metadata.*, allow Fact-Binder ONLY to fill $facts.* slots
        step_binding = bound_steps.get(step_id, {})
        bound_inputs = step_binding.get("inputs", {})
        if cap_id == "cap.cross_source_match":
            bound_inputs = _canonical_cross_source_inputs(bound_inputs, str(resolved_args.get("mode", "")))
        blocked_overrides: list[str] = []
        merged_inputs = _bind_facts_preserving_constants(
            raw_args=raw_args,
            resolved_args=resolved_args,
            bound_inputs=bound_inputs,
            task_ctx=task_ctx,
            blocked=blocked_overrides,
        )
        merged_inputs = _resolve_step_refs(merged_inputs, step_results)

        step_evidence = list(step_binding.get("evidence_refs", []))
        is_pair_map = cap_id == "cap.cross_source_match" and str(merged_inputs.get("mode", "")) == "pair_map_exact"
        if is_pair_map:
            occluded_refs = occluded_pair_table_evidence(
                fact_graph or {}, merged_inputs.get("sources") or {}, step_evidence,
            )
            if occluded_refs:
                merged_inputs["params"] = {**(merged_inputs.get("params") or {}), "has_unreadable": True}
                step_evidence.extend(occluded_refs)
        is_app_eval = cap_id == "cap.applicability_eval" and isinstance(merged_inputs.get("expr"), dict)
        expr_handles_unreadable = False
        if is_app_eval:
            expr_txt = json.dumps(merged_inputs.get("expr"), ensure_ascii=False).lower()
            expr_handles_unreadable = any(
                tok in expr_txt for tok in ("unreadable", "occluded", "blur", "obscured", "supplemental")
            )
        if bool(step_binding.get("is_unreadable", False)) and not expr_handles_unreadable:
            if is_pair_map:
                p_dict = dict(merged_inputs.get("params") or {})
                p_dict["has_unreadable"] = True
                merged_inputs["params"] = p_dict
            else:
                unreadable_out = {
                    "status": "ambiguous",
                    "reason_code": "field_unreadable",
                    "reason": str(step_binding.get("unreadable_reason") or f"步骤 {step_id} 所需目标字段被遮挡或不可读"),
                    "evidence": step_evidence,
                    "capability_ref": cap_ref,
                    "step_id": step_id,
                    "source_quote": chk.get("source_quote", ""),
                }
                if blocked_overrides:
                    unreadable_out["blocked_constant_overrides"] = blocked_overrides
                _apply_step_status_mapping(unreadable_out, chk)
                outcomes.append(unreadable_out)
                continue

        if phase == "special_conflict" and cap_id == "cap.cross_source_match":
            src = merged_inputs.get("sources") if isinstance(merged_inputs.get("sources"), dict) else {}
            if merged_inputs.get("mode") == "all_equal" and "values" not in src and src:
                list_vals = [v for v in src.values() if isinstance(v, list)]
                if len(list_vals) == 1:
                    src = dict(src)
                    src["values"] = list_vals[0]
                    merged_inputs["sources"] = src
            if merged_inputs.get("mode") == "all_equal" and isinstance(src.get("values"), list) and len(src["values"]) <= 1:
                no_conf_out = {
                    "status": "pass",
                    "raw_status": "pass",
                    "reason_code": "no_valid_conflict",
                    "reason": "有效未作废记录至多 1 份，不存在同组材料冲突",
                    "evidence": step_evidence,
                    "capability_ref": cap_ref,
                    "step_id": step_id,
                    "source_quote": chk.get("source_quote", ""),
                }
                if blocked_overrides:
                    no_conf_out["blocked_constant_overrides"] = blocked_overrides
                outcomes.append(no_conf_out)
                continue
            if (
                merged_inputs.get("mode") == "pair_map_exact"
                and not src.get("declared_pairs")
                and isinstance(src.get("actual_pairs"), dict)
                and len(src["actual_pairs"]) <= 1
                and all(not isinstance(v, list) or len({str(x) for x in v}) <= 1 for v in src["actual_pairs"].values())
            ):
                no_conf_out = {
                    "status": "pass",
                    "raw_status": "pass",
                    "reason_code": "no_valid_conflict",
                    "reason": "有效未作废配对记录至多 1 份，不存在同组冲突",
                    "evidence": step_evidence,
                    "capability_ref": cap_ref,
                    "step_id": step_id,
                    "source_quote": chk.get("source_quote", ""),
                }
                if blocked_overrides:
                    no_conf_out["blocked_constant_overrides"] = blocked_overrides
                outcomes.append(no_conf_out)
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
        if blocked_overrides:
            outcome["blocked_constant_overrides"] = blocked_overrides
        _apply_step_status_mapping(outcome, chk)
        outcomes.append(outcome)

    return outcomes


def _exception_carrier_lacks_required_field(fact_graph: dict[str, Any] | None) -> bool:
    """Return True if bound facts explicitly show the exception carrier (e.g. attached tag) also lacks the required field (C04)."""
    if not isinstance(fact_graph, dict):
        return False
    flat: dict[str, Any] = {}
    clr_facts = fact_graph.get("clarification_facts")
    if isinstance(clr_facts, dict):
        flat.update(clr_facts)
    for sb in (fact_graph.get("bound_steps") or fact_graph.get("step_bindings") or {}).values():
        if not isinstance(sb, dict):
            continue
        inp = sb.get("inputs")
        if isinstance(inp, dict):
            for k, v in inp.items():
                if isinstance(v, dict):
                    flat.update(v)
                else:
                    flat[k] = v

    tag_present_keys = (
        "on_attached_tag",
        "tag_has_model",
        "attached_tag_has_model",
        "model_on_tag",
        "model_on_attached_tag",
        "label_on_attached_tag",
        "exception_carrier_has_field",
        "tag_field_present",
    )
    saw_tag_key = False
    for k in tag_present_keys:
        if k in flat and flat[k] is not None:
            saw_tag_key = True
            if bool(flat[k]):
                return False
    # If tag presence was explicitly evaluated and ALL tag-presence flags are False -> both carriers lack the field
    return saw_tag_key


def execute_rule_sop(
    task_ctx: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> dict[str, Any]:
    """Execute full rule SOP precedence tree and return Tray 4 RuleVerdict."""
    sop = task_ctx["compiled_rule"]["sop"]
    checks = sop.get("checks", [])

    # Stage 1: Immediate clarification gates (excluding undefined_threshold, which must not swallow non-gap pass/reject branches per C04)
    clr_verdict = evaluate_clarification_gates(
        sop=sop,
        metadata=task_ctx["metadata"],
        fact_graph=fact_graph,
        capability_resolver=capability_resolver,
        review_date=task_ctx.get("review_date", ""),
        exclude_gap_types={"undefined_threshold"},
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

    # Stage 4: Unified precedence closeout (reject > ambiguous > pass),
    # with C04 undefined_threshold clarification triggered ONLY when outcome genuinely depends on the undefined threshold.
    rejects = [o for o in comp_outcomes if o["status"] == "reject"]
    if rejects:
        if not _exception_carrier_lacks_required_field(fact_graph):
            deferred_clr = evaluate_clarification_gates(
                sop=sop,
                metadata=task_ctx["metadata"],
                fact_graph=fact_graph,
                capability_resolver=capability_resolver,
                review_date=task_ctx.get("review_date", ""),
                include_gap_types={"undefined_threshold"},
            )
            if deferred_clr is not None:
                return deferred_clr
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
        deferred_clr = evaluate_clarification_gates(
            sop=sop,
            metadata=task_ctx["metadata"],
            fact_graph=fact_graph,
            capability_resolver=capability_resolver,
            review_date=task_ctx.get("review_date", ""),
            include_gap_types={"undefined_threshold"},
        )
        if deferred_clr is not None:
            return deferred_clr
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
