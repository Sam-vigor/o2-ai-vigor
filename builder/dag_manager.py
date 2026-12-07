"""Three-layer dependency DAG, transitive impact analysis, and selective reuse (Module 5).

Supports:
- Building build_dag.json with rule_source, capability, and rule_artifact nodes
- Transitive reverse-dependency closure for selective incremental rebuilds (A-INCR-02)
- Byte-identical artifact reuse for unaffected rules
- Structured version diffing (e.g. B001 3.0 vs 3.1 threshold change only, B-BUILD-04)
"""

from __future__ import annotations

import json
import shutil
from collections import deque
from pathlib import Path
from typing import Any

from engine.official.artifact_hash import digest_obj, path_digest


def build_dependency_graph(
    compiled_artifacts: list[dict[str, Any]],
    capability_catalog: list[dict[str, Any]],
    rules_dir: Path | None = None,
) -> dict[str, Any]:
    """Construct standardized 3-layer DAG (rule_source -> rule_artifact <- capability)."""
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []

    for card in sorted(capability_catalog, key=lambda c: (c["cap_id"], c["version"])):
        cap_key = f"{card['cap_id']}@{card['version']}"
        cap_node_id = f"cap:{cap_key}"
        nodes[cap_node_id] = {
            "id": cap_node_id,
            "type": "capability",
            "cap_key": cap_key,
            "sha256": card["code_sha256"],
        }

    for art in sorted(compiled_artifacts, key=lambda a: (a["rule_id"], a["rule_version"])):
        rule_key = f"{art['rule_id']}@{art['rule_version']}"
        src_node_id = f"src:{rule_key}"
        art_node_id = f"art:{rule_key}"
        art_meta = art.get("artifact", {})
        source_hash = str(art_meta.get("source_hash", ""))

        art_sha = ""
        if rules_dir is not None:
            art_file = Path(rules_dir) / f"{rule_key}.json"
            if art_file.is_file():
                art_sha = path_digest(art_file)
        if not art_sha:
            art_sha = digest_obj(art)

        nodes[src_node_id] = {
            "id": src_node_id,
            "type": "rule_source",
            "rule_key": rule_key,
            "sha256": source_hash,
        }
        nodes[art_node_id] = {
            "id": art_node_id,
            "type": "rule_artifact",
            "rule_key": rule_key,
            "artifact_version": str(art_meta.get("version", "")),
            "sha256": art_sha,
        }
        edges.append(
            {
                "from": src_node_id,
                "to": art_node_id,
                "relation": "compiles_to",
            }
        )

        for dep in art_meta.get("dependencies", []):
            cap_key = f"{dep['cap_id']}@{dep['version']}"
            cap_node_id = f"cap:{cap_key}"
            if cap_node_id not in nodes:
                nodes[cap_node_id] = {
                    "id": cap_node_id,
                    "type": "capability",
                    "cap_key": cap_key,
                    "sha256": dep.get("code_sha256", ""),
                }
            edges.append(
                {
                    "from": cap_node_id,
                    "to": art_node_id,
                    "relation": "runtime_dependency",
                }
            )

    sorted_nodes = [nodes[k] for k in sorted(nodes.keys())]
    sorted_edges = sorted(edges, key=lambda e: (e["from"], e["to"], e["relation"]))
    return {
        "schema_version": "1.0",
        "nodes": sorted_nodes,
        "edges": sorted_edges,
    }


def compute_version_diffs(compiled_artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute structured diffs across coexisting versions of the same rule_id (e.g. B001 3.0 vs 3.1)."""
    by_rule_id: dict[str, list[dict[str, Any]]] = {}
    for art in compiled_artifacts:
        by_rule_id.setdefault(str(art["rule_id"]), []).append(art)

    diffs: list[dict[str, Any]] = []
    for rule_id, versions in sorted(by_rule_id.items()):
        if len(versions) < 2:
            continue
        versions_sorted = sorted(versions, key=lambda a: str(a["rule_version"]))
        for base_art, next_art in zip(versions_sorted, versions_sorted[1:]):
            base_params = base_art.get("sop", {}).get("params", {})
            next_params = next_art.get("sop", {}).get("params", {})
            param_changes: dict[str, dict[str, Any]] = {}
            all_keys = sorted(set(base_params.keys()) | set(next_params.keys()))
            for k in all_keys:
                if base_params.get(k) != next_params.get(k):
                    param_changes[k] = {
                        "before": base_params.get(k),
                        "after": next_params.get(k),
                    }

            base_caps = {
                f"{d['cap_id']}@{d['version']}"
                for d in base_art.get("artifact", {}).get("dependencies", [])
            }
            next_caps = {
                f"{d['cap_id']}@{d['version']}"
                for d in next_art.get("artifact", {}).get("dependencies", [])
            }
            diffs.append(
                {
                    "rule_id": rule_id,
                    "from_version": base_art["rule_version"],
                    "to_version": next_art["rule_version"],
                    "param_changes": param_changes,
                    "reused_capabilities": sorted(base_caps & next_caps),
                    "added_capabilities": sorted(next_caps - base_caps),
                    "removed_capabilities": sorted(base_caps - next_caps),
                }
            )
    return diffs


def compute_impact_analysis(
    prev_dag: dict[str, Any] | None,
    curr_rule_packets: list[dict[str, Any]],
    curr_capability_catalog: list[dict[str, Any]],
    prev_rules_dir: Path | None = None,
) -> dict[str, Any]:
    """Compare previous DAG against current rule sources and capabilities.

    Performs transitive closure over prev_dag edges to compute exact affected_rules,
    reused_rules, and regression_scope.
    """
    curr_rule_keys = sorted(
        f"{p['rule_id']}@{p.get('rule_version') or p.get('version')}"
        for p in curr_rule_packets
    )
    curr_src_hashes = {
        f"{p['rule_id']}@{p.get('rule_version') or p.get('version')}": p["source_sha256"]
        for p in curr_rule_packets
    }
    curr_cap_hashes = {
        f"{c['cap_id']}@{c['version']}": c["code_sha256"]
        for c in curr_capability_catalog
    }

    if prev_dag is None or prev_rules_dir is None or not Path(prev_rules_dir).is_dir():
        return {
            "schema_version": "1.0",
            "mode": "full_build",
            "changed_sources": curr_rule_keys,
            "changed_capabilities": sorted(curr_cap_hashes.keys()),
            "affected_rules": curr_rule_keys,
            "reused_rules": [],
            "regression_scope": curr_rule_keys,
            "version_diffs": [],
        }

    prev_nodes = {n["id"]: n for n in prev_dag.get("nodes", [])}
    adj: dict[str, list[str]] = {}
    for edge in prev_dag.get("edges", []):
        adj.setdefault(edge["from"], []).append(edge["to"])

    changed_sources: list[str] = []
    changed_caps: list[str] = []
    dirty_node_ids: set[str] = set()

    # 1. Detect changed or newly added rule sources
    for rkey, sha in sorted(curr_src_hashes.items()):
        src_id = f"src:{rkey}"
        prev_node = prev_nodes.get(src_id)
        prev_art_file = Path(prev_rules_dir) / f"{rkey}.json"
        if prev_node is None or prev_node.get("sha256") != sha or not prev_art_file.is_file():
            changed_sources.append(rkey)
            dirty_node_ids.add(src_id)

    # 2. Detect changed or newly added capabilities
    for ckey, sha in sorted(curr_cap_hashes.items()):
        cap_id = f"cap:{ckey}"
        prev_node = prev_nodes.get(cap_id)
        if prev_node is None or prev_node.get("sha256") != sha:
            changed_caps.append(ckey)
            dirty_node_ids.add(cap_id)

    # 3. Transitive closure (BFS) forward along dependency edges -> affected rule_artifacts
    affected_set: set[str] = set(changed_sources)
    visited: set[str] = set(dirty_node_ids)
    queue: deque[str] = deque(dirty_node_ids)

    while queue:
        cur = queue.popleft()
        for nxt in adj.get(cur, []):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
            nxt_node = prev_nodes.get(nxt)
            if nxt_node and nxt_node.get("type") == "rule_artifact":
                rk = nxt_node.get("rule_key")
                if isinstance(rk, str) and rk in curr_src_hashes:
                    affected_set.add(rk)

    affected_rules = sorted(affected_set)
    reused_rules = sorted(set(curr_rule_keys) - affected_set)

    return {
        "schema_version": "1.0",
        "mode": "incremental_build",
        "changed_sources": sorted(changed_sources),
        "changed_capabilities": sorted(changed_caps),
        "affected_rules": affected_rules,
        "reused_rules": reused_rules,
        "regression_scope": affected_rules,
        "version_diffs": [],
    }


def reuse_unchanged_rule(
    rule_key: str,
    prev_build_dir: Path,
    curr_build_dir: Path,
) -> dict[str, Any]:
    """Copy unchanged rule artifact bytes verbatim and verify SHA256 identity."""
    src_file = Path(prev_build_dir) / "engine" / "rules" / f"{rule_key}.json"
    if not src_file.is_file():
        raise FileNotFoundError(f"无法复用规则 {rule_key}：旧产物不存在 {src_file}")

    dst_dir = Path(curr_build_dir) / "engine" / "rules"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_file = dst_dir / f"{rule_key}.json"

    prev_sha = path_digest(src_file)
    shutil.copy2(src_file, dst_file)
    curr_sha = path_digest(dst_file)
    if prev_sha != curr_sha:
        raise RuntimeError(f"复用规则 {rule_key} 后哈希不一致: {prev_sha} != {curr_sha}")

    artifact = json.loads(dst_file.read_text(encoding="utf-8"))
    return {
        "rule_key": rule_key,
        "artifact": artifact,
        "artifact_sha256": curr_sha,
        "build_status": "reused",
    }
