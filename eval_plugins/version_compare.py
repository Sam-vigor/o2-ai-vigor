"""Module 5: Rule-version isolated baseline vs candidate comparison plugin (L-FUNC-16, P-TASK-09).

Pure deterministic Python. Strictly buckets by `rule_id@rule_version` (never mixes e.g. B001 3.0 & 3.1).
Computes per-bucket and total fixed, regressed, and unchanged audit_unit_ids.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from engine.official import quality


def compare_rule_version_bucket(
    bucket_refs: list[dict[str, Any]],
    bucket_tasks: list[dict[str, Any]],
    base_preds: list[dict[str, Any]],
    cand_preds: list[dict[str, Any]],
    base_ver: dict[str, str] | None = None,
    cand_ver: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compare baseline vs candidate strictly within one rule_id@rule_version bucket."""
    bucket_uids = {r["audit_unit_id"] for r in bucket_refs}
    base_bucket_preds = [p for p in base_preds if isinstance(p, dict) and p.get("audit_unit_id") in bucket_uids]
    cand_bucket_preds = [p for p in cand_preds if isinstance(p, dict) and p.get("audit_unit_id") in bucket_uids]

    base_m = quality.metric(bucket_refs, base_bucket_preds, bucket_tasks, artifact_versions=base_ver)
    cand_m = quality.metric(bucket_refs, cand_bucket_preds, bucket_tasks, artifact_versions=cand_ver)

    base_correct = set(base_m.get("correct_ids", []))
    cand_correct = set(cand_m.get("correct_ids", []))

    fixed = sorted(cand_correct - base_correct)
    regressed = sorted(base_correct - cand_correct)
    unchanged = sorted(bucket_uids - set(fixed) - set(regressed))

    base_q = base_m.get("quality")
    cand_q = cand_m.get("quality")
    delta_q = (cand_q - base_q) if (base_q is not None and cand_q is not None) else None

    first_ref = bucket_refs[0]
    rid = first_ref["rule_id"]
    rver = first_ref["rule_version"]
    return {
        "rule_key": f"{rid}@{rver}",
        "rule_id": rid,
        "rule_version": rver,
        "unit_count": len(bucket_refs),
        "fixed_count": len(fixed),
        "regressed_count": len(regressed),
        "unchanged_count": len(unchanged),
        "fixed_ids": fixed,
        "regressed_ids": regressed,
        "unchanged_ids": unchanged,
        "baseline_quality": base_q,
        "candidate_quality": cand_q,
        "delta_quality": delta_q,
    }


def evaluate(
    inputs: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    references: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Compare baseline_outputs (in context) vs candidate_outputs (outputs) per rule_id@rule_version."""
    plugin_id = "version_compare"
    plugin_version = "1.0.0"
    schema_version = "1.3.1"

    baseline_outputs = (context or {}).get("baseline_outputs")
    if not isinstance(baseline_outputs, list):
        return {
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "input_schema_version": schema_version,
            "metrics": {},
            "diagnostics": [],
            "errors": [
                {
                    "code": "missing_baseline_outputs",
                    "detail": "version_compare 需要 context['baseline_outputs'] 为记录列表",
                }
            ],
        }

    if not references:
        return {
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "input_schema_version": schema_version,
            "metrics": {
                "bucket_count": 0,
                "fixed_count": 0,
                "regressed_count": 0,
                "unchanged_count": 0,
            },
            "diagnostics": [{"note": "empty_reference_set"}],
            "errors": [],
        }

    tasks_by_id = {t["audit_unit_id"]: t for t in inputs if isinstance(t, dict) and "audit_unit_id" in t}
    buckets_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    buckets_task: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for ref in references:
        rkey = f"{ref['rule_id']}@{ref['rule_version']}"
        buckets_ref[rkey].append(ref)
        uid = ref["audit_unit_id"]
        if uid in tasks_by_id:
            buckets_task[rkey].append(tasks_by_id[uid])

    base_ver = (context or {}).get("baseline_artifact_versions")
    cand_ver = (context or {}).get("candidate_artifact_versions") or (context or {}).get("artifact_versions")

    diagnostics: list[dict[str, Any]] = []
    total_fixed = 0
    total_regressed = 0
    total_unchanged = 0

    for rkey in sorted(buckets_ref.keys()):
        res = compare_rule_version_bucket(
            bucket_refs=buckets_ref[rkey],
            bucket_tasks=buckets_task[rkey],
            base_preds=baseline_outputs,
            cand_preds=outputs,
            base_ver=base_ver,
            cand_ver=cand_ver,
        )
        diagnostics.append(res)
        total_fixed += res["fixed_count"]
        total_regressed += res["regressed_count"]
        total_unchanged += res["unchanged_count"]

    return {
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "input_schema_version": schema_version,
        "metrics": {
            "bucket_count": len(diagnostics),
            "fixed_count": total_fixed,
            "regressed_count": total_regressed,
            "unchanged_count": total_unchanged,
        },
        "diagnostics": diagnostics,
        "errors": [],
    }
