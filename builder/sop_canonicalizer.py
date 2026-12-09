"""Deterministic Canonical SOP IR normalizer (zero rule_id hardcoding).

Eliminates cosmetic/structural variance across independent `build` runs by:
1. Canonicalizing AST expressions (uppercase AND/OR/NOT, lowercase leaf ops, field/value keys,
   sorted & deduplicated children, flattened single-child AND/OR).
2. Topologically ordering `checks` (`special_conflict` first, then `compliance` in dependency-safe
   canonical order) and deterministically rewriting `step_id` to `s{idx:02d}_{cap_short}` while
   updating all `$step.<old>.result` references.
3. Sorting `params` keys, standardizing `clarification_id` (`clar_{idx:02d}_{gap_type}`),
   stripping redundant `condition == {"op": "always_true"}`, deduplicating `source_quotes` &
   `normalization`, and sorting `facts_to_check` deterministically.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

_STEP_REF_RE = re.compile(r"^\$step\.([A-Za-z0-9_\-]+)\.result$")


def canonicalize_ast(node: Any) -> Any:
    """Recursively normalize a boolean AST into a deterministic canonical form."""
    if not isinstance(node, dict):
        return copy.deepcopy(node)

    raw_op = node.get("op")
    if not isinstance(raw_op, str) or not raw_op.strip():
        return copy.deepcopy(node)

    op_low = raw_op.strip().lower()
    if op_low in ("always_true", "always_false"):
        return {"op": op_low}

    if op_low in ("and", "or"):
        raw_children = node.get("children")
        if not isinstance(raw_children, list):
            return {"op": op_low.upper(), "children": []}
        norm_children = [canonicalize_ast(c) for c in raw_children]
        # Deduplicate & sort deterministically by canonical JSON representation
        unique_by_key: dict[str, Any] = {}
        for ch in norm_children:
            k = json.dumps(ch, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            unique_by_key[k] = ch
        sorted_children = [unique_by_key[k] for k in sorted(unique_by_key)]
        if len(sorted_children) == 1:
            return sorted_children[0]
        return {"op": op_low.upper(), "children": sorted_children}

    if op_low == "not":
        child = canonicalize_ast(node.get("child"))
        return {"op": "NOT", "child": child}

    # Leaf comparison / exists node
    field = node.get("field") if "field" in node else node.get("left")
    out: dict[str, Any] = {"op": op_low}
    if isinstance(field, str):
        out["field"] = field.strip()
    elif field is not None:
        out["field"] = copy.deepcopy(field)

    if op_low != "exists":
        if "value" in node:
            val = copy.deepcopy(node["value"])
        elif "right" in node:
            val = copy.deepcopy(node["right"])
        else:
            val = None
        if op_low in ("in", "not_in") and isinstance(val, list):
            val = sorted(
                val,
                key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
        if "value" in node or "right" in node:
            out["value"] = val

    return out


def _collect_step_deps(obj: Any) -> set[str]:
    deps: set[str] = set()
    if isinstance(obj, str):
        m = _STEP_REF_RE.match(obj.strip())
        if m:
            deps.add(m.group(1))
    elif isinstance(obj, dict):
        for v in obj.values():
            deps.update(_collect_step_deps(v))
    elif isinstance(obj, list):
        for item in obj:
            deps.update(_collect_step_deps(item))
    return deps


def _rewrite_step_refs(obj: Any, rename_map: dict[str, str]) -> Any:
    if isinstance(obj, str):
        m = _STEP_REF_RE.match(obj.strip())
        if m and m.group(1) in rename_map:
            return f"$step.{rename_map[m.group(1)]}.result"
        return obj
    if isinstance(obj, dict):
        return {k: _rewrite_step_refs(v, rename_map) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rewrite_step_refs(item, rename_map) for item in obj]
    return obj


def _canonical_check_sort_key(chk: dict[str, Any]) -> tuple[Any, ...]:
    phase_rank = 0 if chk.get("phase") == "special_conflict" else 1
    cap_id = str(chk.get("cap_id") or "")
    args = chk.get("args") if isinstance(chk.get("args"), dict) else {}
    mode_or_op = str(args.get("mode") or args.get("operator") or "")
    cond = chk.get("condition")
    cond_sig = json.dumps(cond, ensure_ascii=False, sort_keys=True, separators=(",", ":")) if cond else ""
    args_sig = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (phase_rank, cap_id, mode_or_op, cond_sig, args_sig)


def _topo_canonical_order(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dependency-preserving canonical topological sort of checks."""
    n = len(checks)
    if n <= 1:
        return list(checks)

    id_to_idx = {
        str(c.get("step_id") or f"__idx_{i}"): i for i, c in enumerate(checks)
    }
    deps_of: list[set[int]] = []
    for i, c in enumerate(checks):
        raw_deps = _collect_step_deps(c.get("args"))
        dep_indices = {id_to_idx[d] for d in raw_deps if d in id_to_idx and id_to_idx[d] != i}
        deps_of.append(dep_indices)

    placed: set[int] = set()
    ordered: list[dict[str, Any]] = []
    while len(placed) < n:
        ready = [i for i in range(n) if i not in placed and deps_of[i].issubset(placed)]
        if not ready:
            # Fallback if cyclic (should not happen in valid SOP)
            ready = [i for i in range(n) if i not in placed]
        ready.sort(key=lambda i: _canonical_check_sort_key(checks[i]))
        pick = ready[0]
        placed.add(pick)
        ordered.append(checks[pick])
    return ordered


def canonicalize_sop(sop: dict[str, Any]) -> dict[str, Any]:
    """Deterministically canonicalize a compiled SOP dict without altering semantics."""
    if not isinstance(sop, dict):
        return sop

    out = copy.deepcopy(sop)

    if isinstance(out.get("applicability"), dict):
        out["applicability"] = canonicalize_ast(out["applicability"])

    if isinstance(out.get("params"), dict):
        out["params"] = {k: out["params"][k] for k in sorted(out["params"])}

    if isinstance(out.get("normalization"), list):
        seen_n: set[str] = set()
        dedup_n: list[str] = []
        for x in out["normalization"]:
            if isinstance(x, str) and x not in seen_n:
                seen_n.add(x)
                dedup_n.append(x)
        out["normalization"] = dedup_n

    if isinstance(out.get("facts_to_check"), list):
        norm_facts: list[Any] = []
        for item in out["facts_to_check"]:
            if isinstance(item, dict):
                fi = copy.deepcopy(item)
                if isinstance(fi.get("target_roles"), list):
                    fi["target_roles"] = sorted({str(r) for r in fi["target_roles"]})
                if isinstance(fi.get("fields"), list):
                    fi["fields"] = sorted({str(f) for f in fi["fields"]})
                if isinstance(fi.get("visual_checks"), list):
                    fi["visual_checks"] = sorted({str(v) for v in fi["visual_checks"]})
                norm_facts.append(fi)
            else:
                norm_facts.append(item)
        norm_facts.sort(
            key=lambda x: json.dumps(
                {k: v for k, v in x.items() if k != "fact_id"} if isinstance(x, dict) else x,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        for idx, fi in enumerate(norm_facts, start=1):
            if isinstance(fi, dict):
                fi["fact_id"] = f"f{idx:02d}"
        out["facts_to_check"] = norm_facts

    if isinstance(out.get("checks"), list):
        cleaned_checks: list[dict[str, Any]] = []
        for chk in out["checks"]:
            if not isinstance(chk, dict):
                continue
            c = copy.deepcopy(chk)
            if isinstance(c.get("condition"), dict):
                norm_cond = canonicalize_ast(c["condition"])
                if norm_cond == {"op": "always_true"}:
                    c.pop("condition", None)
                else:
                    c["condition"] = norm_cond
            if c.get("cap_id") == "cap.applicability_eval" and isinstance(c.get("args"), dict):
                if isinstance(c["args"].get("expr"), dict):
                    c["args"]["expr"] = canonicalize_ast(c["args"]["expr"])
            cleaned_checks.append(c)

        ordered_checks = _topo_canonical_order(cleaned_checks)
        rename_map: dict[str, str] = {}
        for idx, c in enumerate(ordered_checks, start=1):
            old_id = str(c.get("step_id") or f"step_{idx}")
            cap_short = str(c.get("cap_id") or "cap").replace("cap.", "")
            new_id = f"s{idx:02d}_{cap_short}"
            rename_map[old_id] = new_id
            c["step_id"] = new_id

        for c in ordered_checks:
            if "args" in c:
                c["args"] = _rewrite_step_refs(c["args"], rename_map)
        out["checks"] = ordered_checks

    if isinstance(out.get("clarifications"), list):
        norm_clrs: list[Any] = []
        for clr in out["clarifications"]:
            if isinstance(clr, dict):
                cc = copy.deepcopy(clr)
                if isinstance(cc.get("trigger_condition"), dict):
                    cc["trigger_condition"] = canonicalize_ast(cc["trigger_condition"])
                norm_clrs.append(cc)
            else:
                norm_clrs.append(clr)
        norm_clrs.sort(
            key=lambda x: json.dumps(
                {k: v for k, v in x.items() if k != "clarification_id"} if isinstance(x, dict) else x,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        for idx, cc in enumerate(norm_clrs, start=1):
            if isinstance(cc, dict):
                gtype = str(cc.get("gap_type") or "gap")
                cc["clarification_id"] = f"clar_{idx:02d}_{gtype}"
        out["clarifications"] = norm_clrs

    return out


def canonicalize_compiled_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Deterministically normalize a top-level `{source_quotes, sop}` compiler payload."""
    if not isinstance(payload, dict):
        return payload
    out = copy.deepcopy(payload)
    if isinstance(out.get("source_quotes"), list):
        seen_q: set[str] = set()
        dedup_q: list[str] = []
        for q in out["source_quotes"]:
            if isinstance(q, str) and q not in seen_q:
                seen_q.add(q)
                dedup_q.append(q)
        out["source_quotes"] = dedup_q
    if isinstance(out.get("sop"), dict):
        out["sop"] = canonicalize_sop(out["sop"])
    return out
