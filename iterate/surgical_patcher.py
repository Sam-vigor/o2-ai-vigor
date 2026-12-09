"""M4: Surgical single-rule SOP patcher & incremental sealer (L2 — Agent Boundary #2).

Strictly constrains edits to individual rule JSON `sop` subtrees inside CANDIDATE_DIR:
  - No edits to shared `.py` capabilities or runtime modules
  - No hardcoded `audit_unit_id` / `sample_id` literals inside patches
  - Preserves byte-identical untouched rules and records parent lineage
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

from builder.packager import clean_junk_and_verify_safe
from builder.policy_builder import compute_artifact_version
from builder.sop_canonicalizer import canonicalize_sop
from builder.sop_validator import extract_runtime_dependencies, validate_sop_artifact
from engine.official.artifact_hash import path_digest
from iterate.dossier_builder import load_rule_authority_docs
from iterate.iterate_contracts import (
    BaselineLockSnapshot,
    ManifestSealError,
    ProposalDecision,
    SurgicalPatchPlan,
    UnsafePatchScopeError,
)
from runtime.cross_verifier import _parse_json_lenient
from runtime.loader import load_and_verify_build_dir


def _build_patch_planner_prompt(
    rule_id: str,
    rule_version: str,
    compiled_rule: dict[str, Any],
    decisions: list[ProposalDecision],
    rule_spec_text: str,
) -> list[dict[str, str]]:
    sys_msg = (
        "你是 O2 规则产物微创修补规划器（SurgicalPatcher）。\n"
        "职责：针对单一规则的已编译 `sop` 对象生成最小粒度 JSON Patch 操作列表，仅修复已核实的 SOP 漏编或参数偏差。\n"
        "硬性约束：\n"
        "1. 每条补丁 path 必须严格以 `/sop/` 开头（只能修改 `/sop/...`，严禁修改 `build_policy`、`artifact` 或任何 `.py` 文件）。\n"
        "2. 严禁出现任何样本 ID（audit_unit_id / sample_id）。\n"
        "3. `source_quote` / `source_quotes` 必须来自权威规则原文。\n"
        "仅输出纯 JSON："
        '{"rationale": str, "sop_diff": [{"op": "replace"|"add"|"remove", "path": "/sop/...", "value": ...}]}'
    )
    user_obj = {
        "rule_id": rule_id,
        "rule_version": rule_version,
        "authoritative_rule_text": rule_spec_text,
        "accepted_intents": [
            {"packet_id": d.packet_id, "reason": d.reason, "patch_intent": d.patch_intent, "citations": d.rule_citations}
            for d in decisions
        ],
        "current_compiled_sop": compiled_rule.get("sop"),
    }
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False, indent=2)},
    ]


def _resolve_parent_container(root: dict[str, Any], pointer: str) -> tuple[Any, str | int]:
    if not pointer.startswith("/sop/"):
        raise UnsafePatchScopeError(f"补丁路径必须严格位于 /sop/ 子树内，禁止访问: {pointer!r}")
    parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer.lstrip("/").split("/")]
    cur: Any = root
    for seg in parts[:-1]:
        if isinstance(cur, list):
            cur = cur[int(seg)]
        elif isinstance(cur, dict):
            if seg not in cur:
                cur[seg] = {}
            cur = cur[seg]
        else:
            raise UnsafePatchScopeError(f"补丁中间路径非容器节点: {pointer!r}")
    last: str | int = parts[-1]
    if isinstance(cur, list) and last != "-":
        last = int(last)
    return cur, last


def apply_sop_diff(compiled_rule: dict[str, Any], sop_diff: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically apply `/sop/...` JSON Patch ops on a deep copy of compiled_rule."""
    patched = copy.deepcopy(compiled_rule)
    for op_item in sop_diff:
        if not isinstance(op_item, dict):
            raise UnsafePatchScopeError("sop_diff 元素必须为对象")
        op = op_item.get("op")
        path = op_item.get("path")
        if op not in ("replace", "add", "remove") or not isinstance(path, str):
            raise UnsafePatchScopeError(f"非法 sop_diff 操作: {op_item!r}")
        parent, key = _resolve_parent_container(patched, path)
        if op == "remove":
            if isinstance(parent, list) and isinstance(key, int):
                parent.pop(key)
            elif isinstance(parent, dict) and str(key) in parent:
                parent.pop(str(key))
        elif op == "add":
            val = copy.deepcopy(op_item.get("value"))
            if isinstance(parent, list):
                if key == "-":
                    parent.append(val)
                else:
                    parent.insert(int(key), val)
            elif isinstance(parent, dict):
                parent[str(key)] = val
        elif op == "replace":
            val = copy.deepcopy(op_item.get("value"))
            if isinstance(parent, list):
                parent[int(key)] = val
            elif isinstance(parent, dict):
                parent[str(key)] = val
    if isinstance(patched.get("sop"), dict):
        patched["sop"] = canonicalize_sop(patched["sop"])
    return patched


def plan_single_rule_patch(
    accepted_decisions: list[ProposalDecision],
    snapshot: BaselineLockSnapshot,
    llm_client: Any | None,
    rules_dir: Path | None = None,
) -> list[SurgicalPatchPlan]:
    """Group accepted decisions by (rule_id, rule_version) and generate minimal SOP patches."""
    if not accepted_decisions or llm_client is None:
        return []

    by_rule: dict[tuple[str, str], list[ProposalDecision]] = {}
    for d in accepted_decisions:
        if d.decision == "accept" and d.target_rule_id and d.target_rule_version:
            by_rule.setdefault((d.target_rule_id, d.target_rule_version), []).append(d)

    plans: list[SurgicalPatchPlan] = []
    for (rid, rver), group in sorted(by_rule.items()):
        rec = snapshot.rule_index.get(f"{rid}@{rver}")
        if not rec:
            continue
        compiled = rec["compiled"]
        spec_text, _, _, _ = load_rule_authority_docs(rid, rver, rules_dir=rules_dir, compiled_rule=compiled)
        msgs = _build_patch_planner_prompt(rid, rver, compiled, group, spec_text)
        try:
            res = llm_client.chat_json(msgs, temperature=0.0)
            raw_txt = res[0] if isinstance(res, tuple) else str(res)
            parsed = _parse_json_lenient(raw_txt)
        except Exception:  # noqa: BLE001
            continue

        sop_diff = parsed.get("sop_diff")
        if not isinstance(sop_diff, list) or not sop_diff:
            continue
        plans.append(
            SurgicalPatchPlan(
                rule_id=rid,
                rule_version=rver,
                sop_diff=sop_diff,
                packet_ids=[d.packet_id for d in group],
                patch_scope="single_rule_sop_only",
                forbidden_check_passed=False,
                rationale=str(parsed.get("rationale") or "").strip(),
            )
        )
    return plans


def validate_patch_safety(
    plan: SurgicalPatchPlan,
    snapshot: BaselineLockSnapshot,
    repair_unit_ids: set[str],
    rules_dir: Path | None = None,
) -> dict[str, Any]:
    """Deterministic safety gate: block non-/sop/ paths, sample-ID hardcoding, .py edits, and invalid SOPs."""
    if plan.patch_scope != "single_rule_sop_only":
        raise UnsafePatchScopeError(f"禁止的 patch_scope: {plan.patch_scope!r}")
    if not plan.sop_diff:
        raise UnsafePatchScopeError("sop_diff 不能为空")

    for op in plan.sop_diff:
        path = op.get("path") if isinstance(op, dict) else None
        if not isinstance(path, str) or not path.startswith("/sop/"):
            raise UnsafePatchScopeError(f"补丁越界，只允许修改 /sop/ 子树: {path!r}")

    diff_text = json.dumps(plan.sop_diff, ensure_ascii=False)
    for uid in repair_unit_ids:
        if uid and uid in diff_text:
            raise UnsafePatchScopeError(f"检测到样本 ID 硬编码过拟合风险: {uid}")
    if ".py" in diff_text.lower() or "engine/capabilities" in diff_text.lower() or "runtime/" in diff_text.lower():
        raise UnsafePatchScopeError("禁止在规则补丁中引用或修改任何 .py 共享代码路径")

    rule_key = f"{plan.rule_id}@{plan.rule_version}"
    rec = snapshot.rule_index.get(rule_key)
    if rec is None:
        raise UnsafePatchScopeError(f"基线中不存在目标规则: {rule_key}")

    patched_rule = apply_sop_diff(rec["compiled"], plan.sop_diff)

    cap_reg_path = snapshot.base_dir / "engine" / "capabilities" / "cap_registry.json"
    cap_catalog = json.loads(cap_reg_path.read_text(encoding="utf-8"))

    spec_text, gen_text, _, raw_pkt = load_rule_authority_docs(
        plan.rule_id, plan.rule_version, rules_dir=rules_dir, compiled_rule=patched_rule
    )
    rule_packet = raw_pkt or {
        "rule_id": plan.rule_id,
        "version": plan.rule_version,
        "rule_text": spec_text or "\n".join(patched_rule.get("source_quotes", [])),
    }
    errs = validate_sop_artifact(patched_rule, rule_packet, gen_text, "", cap_catalog)
    if errs:
        raise UnsafePatchScopeError(f"补丁合入后未通过 SOP 静态合法性校验: {errs}")

    deps = extract_runtime_dependencies(patched_rule, cap_catalog)
    patched_art = dict(patched_rule.get("artifact", {}))
    patched_art["dependencies"] = deps
    patched_art["version"] = compute_artifact_version(
        rule_id=plan.rule_id,
        rule_version=plan.rule_version,
        source_quotes=list(patched_rule.get("source_quotes", [])),
        sop_payload=patched_rule["sop"],
        build_policy=patched_rule["build_policy"],
        source_hash=str(patched_art.get("source_hash", "")),
        dependencies=deps,
    )
    patched_rule["artifact"] = patched_art
    plan.forbidden_check_passed = True
    return patched_rule


def materialize_candidate_dir(
    snapshot: BaselineLockSnapshot,
    plans: list[SurgicalPatchPlan],
    out_dir: Path,
    work_dir: Path,
    repair_unit_ids: set[str] | None = None,
    rules_dir: Path | None = None,
) -> tuple[Path, str, str]:
    """Build CANDIDATE_DIR safely in staging, re-seal manifest, verify integrity, and move atomically."""
    out_path = Path(out_dir)
    if out_path.exists():
        raise ManifestSealError(f"目标候选目录已存在: {out_path}")

    staging = Path(work_dir) / "staging_candidate"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(snapshot.base_dir, staging)

    action = "changed" if plans else "no_change"
    manifest = copy.deepcopy(snapshot.manifest)
    entries_by_key = {f"{e['rule_id']}@{e['rule_version']}": e for e in manifest.get("entries", [])}

    for plan in plans:
        patched_rule = validate_patch_safety(plan, snapshot, repair_unit_ids or set(), rules_dir=rules_dir)
        rkey = f"{plan.rule_id}@{plan.rule_version}"
        rel_path = entries_by_key[rkey]["path"]
        target_file = staging / rel_path
        target_file.write_text(
            json.dumps(patched_rule, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        entries_by_key[rkey]["sha256"] = path_digest(target_file)
        entries_by_key[rkey]["artifact_version"] = patched_rule["artifact"]["version"]

    # Record parent lineage without corrupting manifest entries
    lineage_file = staging / "lineage.json"
    lineage_file.write_text(
        json.dumps(
            {
                "parent_artifact_sha256": snapshot.base_artifact_sha256,
                "action": action,
                "patched_rules": [f"{p.rule_id}@{p.rule_version}" for p in plans],
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    if plans:
        manifest_path = staging / "artifact_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    clean_junk_and_verify_safe(staging)
    try:
        load_and_verify_build_dir(staging, verify_hashes=True)
    except Exception as exc:  # noqa: BLE001
        raise ManifestSealError(f"候选目录封存完整性校验失败: {exc}") from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staging), str(out_path))
    cand_sha = path_digest(out_path)
    return out_path, cand_sha, action
