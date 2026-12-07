"""Module 2: Metadata preflight & applicability short-circuit (zero vision cost).

100% deterministic code:
- Invokes build capability cap.applicability_eval@1.0.0 strictly on metadata
- Short-circuits not_applicable -> pass/rule_not_applicable and unknown -> ambiguous
- Uses official contracts.visual_evidence_required to detect 7 metadata-only cases
"""

from __future__ import annotations

from typing import Any, Callable

from engine.official import contracts
from runtime.exceptions import ArtifactBindingError, SopExecutionError


def run_metadata_preflight(
    task_ctx: dict[str, Any],
    raw_task: dict[str, Any],
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> dict[str, Any]:
    """Run zero-vision metadata preflight before invoking visual tools.

    Returns:
        {
            "applicability": "applicable | not_applicable | unknown",
            "missing_fields": list[str],
            "short_circuit_verdict": dict | None,
            "skip_vision": bool,
        }
    """
    rule_key = task_ctx["rule_key"]
    art_sha = task_ctx["artifact_sha256"]
    sop = task_ctx["compiled_rule"].get("sop", {})
    source_quotes = task_ctx["compiled_rule"].get("source_quotes", [])

    try:
        eval_app = capability_resolver("cap.applicability_eval", "1.0.0")
    except KeyError as exc:
        raise ArtifactBindingError(
            "缺少核心能力 cap.applicability_eval@1.0.0",
            error_code="ERR_ARTIFACT_CAP_MISSING",
            stage="infer.module_2_preflight",
            upstream_ref={"rule_key": rule_key, "artifact_sha256": art_sha, "cap_ref": "cap.applicability_eval@1.0.0"},
        ) from exc

    app_expr = sop.get("applicability")
    try:
        app_status, missing_fields = eval_app(app_expr, task_ctx["metadata"])
    except Exception as exc:
        raise SopExecutionError(
            f"适用性表达式求值失败: {exc}",
            error_code="ERR_SOP_EXEC_APPLICABILITY_FAILED",
            stage="infer.module_2_preflight",
            upstream_ref={
                "rule_key": rule_key,
                "artifact_sha256": art_sha,
                "step_id": "applicability",
                "cap_ref": "cap.applicability_eval@1.0.0",
            },
        ) from exc

    if app_status == "not_applicable":
        return {
            "applicability": "not_applicable",
            "missing_fields": [],
            "skip_vision": True,
            "short_circuit_verdict": {
                "label": "pass",
                "applicability": "not_applicable",
                "reason_code": "rule_not_applicable",
                "reason_summary": f"申报条件不满足规则 {rule_key} 适用范围，该规则不施加约束",
                "decided_phase": "applicability_short_circuit",
                "triggered_clarification_id": None,
                "matched_source_quotes": source_quotes[:2],
                "used_capabilities": ["cap.applicability_eval@1.0.0"],
                "decisive_fact_refs": [],
            },
        }

    if app_status == "unknown":
        miss_str = ", ".join(missing_fields) if missing_fields else "关键适用条件"
        return {
            "applicability": "unknown",
            "missing_fields": missing_fields,
            "skip_vision": True,
            "short_circuit_verdict": {
                "label": "ambiguous",
                "applicability": "unknown",
                "reason_code": "applicability_unknown",
                "reason_summary": f"申报元数据缺少适用条件字段 ({miss_str})，严禁根据图片猜测，无法确定规则是否适用",
                "decided_phase": "applicability_short_circuit",
                "triggered_clarification_id": None,
                "matched_source_quotes": source_quotes[:2],
                "used_capabilities": ["cap.applicability_eval@1.0.0"],
                "decisive_fact_refs": [],
            },
        }

    # app_status == "applicable": check 7 metadata-only boundary cases via official contracts.py
    needs_visual = contracts.visual_evidence_required(raw_task, "applicable")
    return {
        "applicability": "applicable",
        "missing_fields": [],
        "skip_vision": not needs_visual,
        "short_circuit_verdict": None,
    }
