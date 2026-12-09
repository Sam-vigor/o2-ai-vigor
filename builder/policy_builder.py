"""Deterministic engineering build_policy assembler (Module 2: B-SOP-06).

Strictly separates governance/build_policy from judgment SOP, strips any secret
keys from config, and computes deterministic content-hash artifact versions.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from builder.sop_canonicalizer import canonicalize_sop
from engine.official.artifact_hash import digest_obj

_SECRET_KEY_SUBSTRINGS = ("api_key", "apikey", "token", "secret", "password", "authorization")
_POLICY_KEYS = {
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
}


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(sub in kl for sub in _SECRET_KEY_SUBSTRINGS):
                continue
            cleaned[k] = _strip_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_secrets(item) for item in obj]
    return obj


def load_global_governance_policy(
    config: dict[str, Any],
    default_path: Path,
) -> dict[str, Any]:
    """Load default_governance.json and merge non-sensitive model config from config."""
    base = json.loads(Path(default_path).read_text(encoding="utf-8"))
    safe_cfg = _strip_secrets(config if isinstance(config, dict) else {})

    model_cfg = copy.deepcopy(base.get("model_and_tool_config", {}))
    if isinstance(safe_cfg.get("model"), str) and safe_cfg["model"].strip():
        model_cfg["model"] = safe_cfg["model"].strip()
    if isinstance(safe_cfg.get("provider"), str) and safe_cfg["provider"].strip():
        model_cfg["provider"] = safe_cfg["provider"].strip()
    if isinstance(safe_cfg.get("temperature"), (int, float)) and not isinstance(
        safe_cfg.get("temperature"), bool
    ):
        model_cfg["temperature"] = float(safe_cfg["temperature"])
    if isinstance(safe_cfg.get("model_and_tool_config"), dict):
        model_cfg.update(_strip_secrets(safe_cfg["model_and_tool_config"]))

    base["model_and_tool_config"] = _strip_secrets(model_cfg)
    return base


def _resolve_check_bound_params(
    args: dict[str, Any],
    sop_params: dict[str, Any],
) -> dict[str, Any]:
    bound: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str) and v.startswith("$params."):
            pkey = v[len("$params.") :]
            if pkey in sop_params:
                bound[pkey] = sop_params[pkey]
        elif k != "mode":
            bound[k] = v
    return bound


def derive_rule_build_policy(
    rule_packet: dict[str, Any],
    sop_payload: dict[str, Any],
    dependencies: list[dict[str, str]],
    capability_catalog: list[dict[str, Any]],
    global_policy: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically derive per-rule build_policy from dependencies, SOP, and global governance."""
    catalog_index = {
        (card["cap_id"], card["version"]): card for card in capability_catalog
    }
    atomic_capabilities = [f"{d['cap_id']}@{d['version']}" for d in dependencies]

    sop_params = sop_payload.get("params", {}) if isinstance(sop_payload.get("params"), dict) else {}
    checks = sop_payload.get("checks", []) if isinstance(sop_payload.get("checks"), list) else []

    # Map each capability to rule-specific bound parameters
    cap_params_map: dict[str, dict[str, Any]] = {}
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        cap_ref = f"{chk.get('cap_id')}@{chk.get('cap_version')}"
        args = chk.get("args", {}) if isinstance(chk.get("args"), dict) else {}
        bound = _resolve_check_bound_params(args, sop_params)
        cap_params_map.setdefault(cap_ref, {}).update(bound)

    reuse_decisions: list[dict[str, Any]] = []
    for dep in dependencies:
        cap_ref = f"{dep['cap_id']}@{dep['version']}"
        card = catalog_index.get((dep["cap_id"], dep["version"]), {})
        category = card.get("category", "shared")
        desc = card.get("description", "共享确定性能力")
        rule_params = cap_params_map.get(cap_ref, {})
        if rule_params:
            rationale = (
                f"复用版本化确定性能力 {cap_ref}（类别: {category}，{desc}），"
                f"规则特有参数 {json.dumps(rule_params, ensure_ascii=False, sort_keys=True)} "
                f"保存于本规则产物 sop.params 中，未修改共享代码逻辑。"
            )
        else:
            rationale = (
                f"复用版本化确定性能力 {cap_ref}（类别: {category}，{desc}），"
                f"统一执行通用核验与结构化输出，未硬编码规则 ID。"
            )
        reuse_decisions.append(
            {
                "capability": cap_ref,
                "reused": True,
                "code_sha256": dep["code_sha256"],
                "rule_specific_params": rule_params,
                "rationale": rationale,
            }
        )

    # Aggregate data requirements from rule_packet and sop.facts_to_check
    data_req_seen: list[str] = []
    for role in rule_packet.get("material_role_candidates", []):
        if isinstance(role, str) and role.strip() and role not in data_req_seen:
            data_req_seen.append(role.strip())
    for fact_item in sop_payload.get("facts_to_check", []):
        if isinstance(fact_item, dict):
            for role in fact_item.get("target_roles", []):
                if isinstance(role, str) and role.strip() and role not in data_req_seen:
                    data_req_seen.append(role.strip())

    return {
        "atomic_capabilities": atomic_capabilities,
        "reuse_decisions": reuse_decisions,
        "data_requirements": data_req_seen,
        "labeling_plan": copy.deepcopy(global_policy["labeling_plan"]),
        "model_and_tool_config": copy.deepcopy(global_policy["model_and_tool_config"]),
        "evaluation_plugins": copy.deepcopy(global_policy["evaluation_plugins"]),
        "quality_gates": copy.deepcopy(global_policy["quality_gates"]),
        "resource_budget": copy.deepcopy(global_policy["resource_budget"]),
        "promotion_conditions": copy.deepcopy(global_policy["promotion_conditions"]),
        "rollback_conditions": copy.deepcopy(global_policy["rollback_conditions"]),
    }


def compute_artifact_version(
    rule_id: str,
    rule_version: str,
    source_quotes: list[str],
    sop_payload: dict[str, Any],
    build_policy: dict[str, Any],
    source_hash: str,
    dependencies: list[dict[str, str]],
    base_semver: str = "v1.0.0",
) -> str:
    """Compute deterministic content-hash-prefixed artifact version (e.g. v1.0.0-a1b2c3d4e5f6)."""
    digest = digest_obj(
        {
            "rule_id": rule_id,
            "rule_version": rule_version,
            "source_quotes": source_quotes,
            "sop": sop_payload,
            "build_policy": build_policy,
            "source_hash": source_hash,
            "dependencies": dependencies,
        }
    )
    return f"{base_semver}-{digest[:12]}"


def assemble_compiled_rule_artifact(
    rule_packet: dict[str, Any],
    source_quotes: list[str],
    sop_payload: dict[str, Any],
    build_policy: dict[str, Any],
    dependencies: list[dict[str, str]],
    artifact_version: str | None = None,
) -> dict[str, Any]:
    """Assemble Tray 3 (CompiledRuleArtifact) strictly aligned with official template."""
    rule_id = str(rule_packet["rule_id"])
    rule_version = str(rule_packet.get("rule_version") or rule_packet.get("version"))
    source_hash = str(rule_packet["source_sha256"])

    # Enforce strict SOP vs build_policy separation
    leaked = set(sop_payload.keys()) & _POLICY_KEYS
    if leaked:
        raise ValueError(f"SOP 与 build_policy 混杂，发现违规字段: {sorted(leaked)}")
    missing_policy = _POLICY_KEYS - set(build_policy.keys())
    if missing_policy:
        raise ValueError(f"build_policy 缺少必填字段: {sorted(missing_policy)}")

    sop_canonical = canonicalize_sop(sop_payload)
    version_str = artifact_version or compute_artifact_version(
        rule_id=rule_id,
        rule_version=rule_version,
        source_quotes=source_quotes,
        sop_payload=sop_canonical,
        build_policy=build_policy,
        source_hash=source_hash,
        dependencies=dependencies,
    )

    return {
        "rule_id": rule_id,
        "rule_version": rule_version,
        "source_quotes": list(source_quotes),
        "sop": sop_canonical,
        "build_policy": copy.deepcopy(build_policy),
        "artifact": {
            "version": version_str,
            "source_hash": source_hash,
            "dependencies": copy.deepcopy(dependencies),
        },
    }
