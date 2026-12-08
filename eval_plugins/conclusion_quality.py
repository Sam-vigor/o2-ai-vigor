"""Module 3: Conclusion quality evaluation plugin (L-FUNC-01 ~ L-FUNC-09).

Pure deterministic Python backed by engine.official.quality and contracts.
Implements the standard plugin signature: evaluate(inputs, outputs, references, context) -> dict.
"""

from __future__ import annotations

from typing import Any

from engine.official import contracts, quality


def evaluate(
    inputs: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    references: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate conclusion accuracy, applicability accuracy, decisive coverage, and joint quality."""
    del context  # Optional context fields handled safely below if needed later
    plugin_id = "conclusion_quality"
    plugin_version = "1.0.0"
    schema_version = "1.3.1"

    if not references:
        valid_pred_count = sum(
            1
            for p in (outputs or [])
            if isinstance(p, dict) and contracts.nonempty(p.get("audit_unit_id"), 256)
        )
        unidentified_cnt = len(outputs or []) - valid_pred_count
        return {
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "input_schema_version": schema_version,
            "metrics": {
                "all": 0,
                "correct": 0,
                "label_only_correct": 0,
                "applicability_correct": 0,
                "binary_correct": 0,
                "binary_truth": 0,
                "accuracy": None,
                "label_only_accuracy": None,
                "applicability_accuracy": None,
                "machine_review_rate": None,
                "machine_accuracy": None,
                "correct_decisive_coverage": None,
                "quality": None,
                "pass": 0,
                "reject": 0,
                "ambiguous": 0,
                "invalid": 0,
                "missing": 0,
                "error": 0,
                "extraneous": valid_pred_count,
                "unidentified_invalid_records": unidentified_cnt,
            },
            "diagnostics": [{"note": "empty_reference_set"}],
            "errors": [],
        }

    m = quality.metric(references, outputs, inputs)

    ref_by_id = {r["audit_unit_id"]: r for r in references}
    correct_set = set(m.get("correct_ids", []))
    outcomes = m.get("outcomes", {})
    issues_map = m.get("issues", {})

    diagnostics: list[dict[str, Any]] = []
    for uid, ref in ref_by_id.items():
        diagnostics.append(
            {
                "audit_unit_id": uid,
                "rule_id": ref.get("rule_id"),
                "rule_version": ref.get("rule_version"),
                "expected_label": ref.get("label"),
                "expected_applicability": ref.get("applicability"),
                "outcome": outcomes.get(uid),
                "joint_correct": uid in correct_set,
                "issues": list(issues_map.get(uid, [])),
            }
        )

    metrics = {
        "all": m["all"],
        "correct": m["correct"],
        "label_only_correct": m["label_only_correct"],
        "applicability_correct": m["applicability_correct"],
        "binary_correct": m["binary_correct"],
        "binary_truth": m["binary_truth"],
        "accuracy": m["accuracy"],
        "label_only_accuracy": m["label_only_accuracy"],
        "applicability_accuracy": m["applicability_accuracy"],
        "machine_review_rate": m["machine_review_rate"],
        "machine_accuracy": m["machine_accuracy"],
        "correct_decisive_coverage": m["correct_decisive_coverage"],
        "quality": m["quality"],
        "pass": m["pass"],
        "reject": m["reject"],
        "ambiguous": m["ambiguous"],
        "invalid": m["invalid"],
        "missing": m["missing"],
        "error": m["error"],
        "extraneous": m["extraneous"],
        "unidentified_invalid_records": m["unidentified_invalid_records"],
    }

    return {
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "input_schema_version": schema_version,
        "metrics": metrics,
        "diagnostics": diagnostics,
        "errors": [],
    }
