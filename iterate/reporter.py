"""M6: Compliance audit trail & VersionRegistry reporter (L3).

Produces:
  - iteration_report.json (schema_version="1.3.1", action, base_artifact_sha256, parent_artifact_sha256, decisions[])
  - badcases.json (strictly aligned with official badcase空模板.json, NEVER template_only=True)
Also registers baseline + candidate releases in VersionRegistry for one-click rollback (B-ITER-04).
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

from builder.version_manager import VersionRegistry
from engine.official.artifact_hash import path_digest
from iterate.gatekeeper import assert_baseline_unmodified
from iterate.iterate_contracts import (
    SCHEMA_VERSION,
    BadcaseRecord,
    BaselineLockSnapshot,
    CaseDossier,
    FeedbackPacket,
    IterationReport,
    ProposalDecision,
    RegressionCheckResult,
)


def build_iteration_report(
    feedback: FeedbackPacket,
    snapshot: BaselineLockSnapshot,
    engine_sha256: str,
    action: str,
    decisions: list[ProposalDecision],
    baseline_summary: dict[str, Any],
    regression_result: RegressionCheckResult | None = None,
) -> IterationReport:
    """Assemble standard 1.3.1 iteration_report.json covering 100% of feedback packets."""
    decision_rows: list[dict[str, Any]] = []
    counts = {"accept": 0, "reject": 0, "defer": 0}
    for d in decisions:
        counts[d.decision] = counts.get(d.decision, 0) + 1
        decision_rows.append(
            {
                "packet_id": d.packet_id,
                "audit_unit_id": d.audit_unit_id,
                "decision": d.decision,
                "error_category": d.error_category,
                "reason": d.reason,
                "rule_citations": list(d.rule_citations),
                "target_rule_id": d.target_rule_id,
                "target_rule_version": d.target_rule_version,
            }
        )

    summary = {
        "decision_counts": counts,
        "baseline_repair_summary": baseline_summary,
        "local_regression": regression_result.to_dict() if regression_result is not None else None,
        "engine_artifact_sha256": engine_sha256,
        "candidate_artifact_sha256_scope": "engine_directory",
        "release_root_sha256_location": "external_version_registry",
    }

    return IterationReport(
        schema_version=SCHEMA_VERSION,
        feedback_id=feedback.feedback_id,
        action=action,
        base_artifact_sha256=snapshot.base_artifact_sha256,
        candidate_artifact_sha256=engine_sha256,
        parent_artifact_sha256=snapshot.base_artifact_sha256,
        decisions=decision_rows,
        summary=summary,
    )


def build_badcase_records(
    dossiers: list[CaseDossier],
    decisions: list[ProposalDecision],
) -> list[BadcaseRecord]:
    """Generate structured BadcaseRecord rows aligned with official badcase空模板.json (no template_only)."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    dec_by_pkt = {d.packet_id: d for d in decisions}
    records: list[BadcaseRecord] = []

    for idx, dossier in enumerate(dossiers, start=1):
        item = dossier.feedback_item
        dec = dec_by_pkt[item.packet_id]
        unit = dossier.unit_input or {}
        pred = dossier.baseline_prediction or {}
        rid = str(dossier.rule_id or unit.get("rule_id") or "")
        rver = str(dossier.rule_version or unit.get("rule_version") or "")
        rule_entry = (dossier.compiled_sop or {})
        sop_ver = str(pred.get("artifact_version") or "unknown")
        art_ver = str(pred.get("artifact_version") or "unknown")
        if not sop_ver or sop_ver == "unknown":
            sop_ver = f"{rid}@{rver}" if rid else "unknown"

        corr_status = (
            "accepted" if dec.decision == "accept" else ("rejected" if dec.decision == "reject" else "deferred")
        )
        ev = list(pred.get("evidence") or [])
        if not ev and isinstance(dossier.fact_graph, dict):
            ev = []

        records.append(
            BadcaseRecord(
                case_id=f"case-{idx:04d}-{item.packet_id}",
                audit_unit_id=item.audit_unit_id,
                sample_id=str(unit.get("sample_id") or ""),
                rule_id=rid,
                rule_version=rver,
                sop_version=sop_ver if not rule_entry else f"{rid}@{rver}",
                artifact_version=art_ver,
                previous_label=pred.get("label"),
                corrected_label=None,
                correction_status=corr_status,
                correction_source=item.teacher_source,
                error_category=dec.error_category,
                evidence=ev,
                teacher_proposal={
                    "packet_id": item.packet_id,
                    "teacher_proposal": item.teacher_proposal,
                    "teacher_source": item.teacher_source,
                },
                adoption_decision=dec.decision,
                feedback_time=now_iso,
                reason=dec.reason,
                rule_citations=list(dec.rule_citations),
            )
        )
    return records


def write_audit_artifacts_and_register(
    out_dir: Path,
    report: IterationReport,
    badcases: list[BadcaseRecord],
    snapshot: BaselineLockSnapshot,
    registry_path: Path | None = None,
) -> tuple[str, Path, Path]:
    """Write iteration_report.json & badcases.json cleanly, register version lineage, verify baseline intact."""
    out_p = Path(out_dir).resolve()
    rep_path = out_p / "iteration_report.json"
    bc_path = out_p / "badcases.json"

    rep_dict = report.to_dict()
    rep_path.write_text(
        json.dumps(rep_dict, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    bc_dicts = []
    for bc in badcases:
        d = bc.to_dict()
        d.pop("template_only", None)
        bc_dicts.append(d)
    bc_path.write_text(
        json.dumps(bc_dicts, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    final_sha = path_digest(out_p)

    if registry_path is not None:
        reg = VersionRegistry(Path(registry_path))
        reg.register_build_release(
            snapshot.base_dir,
            snapshot.base_artifact_sha256,
            parent_sha256=None,
            note="baseline_locked_for_iterate",
        )
        reg.register_build_release(
            out_p,
            final_sha,
            parent_sha256=snapshot.base_artifact_sha256,
            note=f"iterate:{report.feedback_id}:{report.action}",
        )

    assert_baseline_unmodified(snapshot)
    return final_sha, rep_path, bc_path
