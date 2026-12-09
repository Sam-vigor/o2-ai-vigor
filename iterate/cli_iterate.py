"""Main CLI entrypoint for the `iterate` stage (M1 -> M2 -> M3 -> M4 -> M5 -> M6).

Supports:
  python -m iterate.cli_iterate iterate --base BUILD_DIR --feedback FEEDBACK_JSON \
      --input REPAIR_JSONL --out CANDIDATE_DIR [--rules-dir DIR] [--registry PATH] [--max-workers N] [--no-llm]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from builder.sop_compiler import DeepSeekClient
from engine.official import contracts
from engine.official.artifact_hash import path_digest
from iterate.dossier_builder import build_case_dossiers
from iterate.gatekeeper import (
    load_and_validate_feedback,
    lock_baseline_snapshot,
    validate_iterate_request,
)
from iterate.iterate_contracts import (
    IterateRequest,
    IterationReport,
    UnsafePatchScopeError,
)
from iterate.proposal_auditor import audit_all_proposals
from iterate.regression_guard import (
    apply_fuse_and_rebuild_if_needed,
    evaluate_local_regression,
)
from iterate.reporter import (
    build_badcase_records,
    build_iteration_report,
    write_audit_artifacts_and_register,
)
from iterate.surgical_patcher import (
    materialize_candidate_dir,
    plan_single_rule_patch,
    validate_patch_safety,
)


def run_iterate(
    base_dir: Path,
    feedback_path: Path,
    input_path: Path,
    out_dir: Path,
    *,
    rules_dir: Path | None = None,
    registry_path: Path | None = None,
    max_workers: int = 4,
    llm_client: Any | None = None,
    infer_fn: Callable[..., dict[str, Any]] | None = None,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
) -> IterationReport:
    """Orchestrate M1 -> M2 -> M3 -> M4 -> M5 -> M6 cleanly with zero-regression guarantee."""
    req = IterateRequest(
        base_dir=Path(base_dir),
        feedback_path=Path(feedback_path),
        input_path=Path(input_path),
        out_dir=Path(out_dir),
    )
    validate_iterate_request(req)
    feedback = load_and_validate_feedback(req.feedback_path)
    snapshot = lock_baseline_snapshot(req.base_dir, feedback.base_artifact_sha256)

    runtime_cfg: dict[str, Any] | None = None
    rt_cfg_path = snapshot.base_dir / "engine" / "runtime_config.json"
    if rt_cfg_path.is_file():
        try:
            runtime_cfg = json.loads(rt_cfg_path.read_text(encoding="utf-8"))
        except Exception:
            runtime_cfg = None

    if llm_client is None and use_deepseek:
        llm_client = DeepSeekClient(role="iterate", runtime_config=runtime_cfg)

    tasks = contracts.read_rows(req.input_path, missing_ok=False)
    repair_unit_ids = {t["audit_unit_id"] for t in tasks if isinstance(t, dict) and "audit_unit_id" in t}

    work_dir = Path(tempfile.mkdtemp(prefix="o2_iterate_"))
    try:
        # M2: Baseline reproduction & CaseDossiers
        dossiers, baseline_summary, baseline_preds = build_case_dossiers(
            feedback=feedback,
            input_path=req.input_path,
            snapshot=snapshot,
            rules_dir=rules_dir,
            work_dir=work_dir,
            max_workers=max_workers,
            infer_fn=infer_fn,
            vlm_client=vlm_client,
            binder_client=binder_client,
            use_deepseek=use_deepseek,
        )

        # M3: Redline filter -> Constrained LLM audit -> Citation verification
        decisions = audit_all_proposals(dossiers, llm_client=llm_client)
        accepted = [d for d in decisions if d.decision == "accept"]

        # M4: Surgical patch planning & safety pre-validation
        raw_plans = plan_single_rule_patch(accepted, snapshot, llm_client=llm_client, rules_dir=rules_dir)
        safe_plans = []
        planned_pids: set[str] = set()
        for plan in raw_plans:
            try:
                validate_patch_safety(plan, snapshot, repair_unit_ids, rules_dir=rules_dir)
                safe_plans.append(plan)
                planned_pids.update(plan.packet_ids)
            except UnsafePatchScopeError as exc:
                for d in decisions:
                    if d.packet_id in plan.packet_ids and d.decision == "accept":
                        d.decision = "defer"
                        d.error_category = "unsafe_patch_defer"
                        d.reason = f"补丁未通过作用域安全门禁，已降级 defer: {exc.message}"
                        d.patch_intent = None
                        d.decided_by = "guard"

        # Downgrade any accepted decision that failed to yield a concrete safe plan
        for d in decisions:
            if d.decision == "accept" and d.packet_id not in planned_pids:
                d.decision = "defer"
                d.error_category = "unsafe_patch_defer"
                d.reason = "未能生成通过静态安检的单规则最小补丁，按零退化原则降级 defer。"
                d.patch_intent = None
                d.decided_by = "guard"

        cand_out, _, action = materialize_candidate_dir(
            snapshot=snapshot,
            plans=safe_plans,
            out_dir=req.out_dir,
            work_dir=work_dir,
            repair_unit_ids=repair_unit_ids,
            rules_dir=rules_dir,
        )

        # M5: Local zero-regression guard & automatic circuit-breaker fuse
        reg_check = evaluate_local_regression(
            candidate_dir=cand_out,
            input_path=req.input_path,
            baseline_preds=baseline_preds,
            accepted_decisions=[d for d in decisions if d.decision == "accept"],
            work_dir=work_dir,
            plans=safe_plans,
            max_workers=max_workers,
            infer_fn=infer_fn,
            vlm_client=vlm_client,
            binder_client=binder_client,
            use_deepseek=use_deepseek,
        )
        if not reg_check.passed:
            decisions, cand_out, _, action, reg_check = apply_fuse_and_rebuild_if_needed(
                snapshot=snapshot,
                decisions=decisions,
                plans=safe_plans,
                check_result=reg_check,
                out_dir=req.out_dir,
                work_dir=work_dir,
                input_path=req.input_path,
                baseline_preds=baseline_preds,
                rules_dir=rules_dir,
                max_workers=max_workers,
                infer_fn=infer_fn,
                vlm_client=vlm_client,
                binder_client=binder_client,
                use_deepseek=use_deepseek,
            )

        # M6: Audit trail & VersionRegistry registration
        engine_sha = path_digest(cand_out / "engine")
        report = build_iteration_report(
            feedback=feedback,
            snapshot=snapshot,
            engine_sha256=engine_sha,
            action=action,
            decisions=decisions,
            baseline_summary=baseline_summary,
            regression_result=reg_check,
        )
        # Preserve the exact run used for this decision before temporary work is removed.
        evidence_dir = cand_out / "iteration_evidence"
        evidence_dir.mkdir(exist_ok=True)
        prediction_snapshot = evidence_dir / "baseline_predictions.jsonl"
        prediction_snapshot.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for _, row in sorted(baseline_preds.items())),
            encoding="utf-8",
        )
        input_snapshot = evidence_dir / "repair_inputs.jsonl"
        shutil.copy2(req.input_path, input_snapshot)
        report.summary["baseline_prediction_snapshot"] = {
            "path": "iteration_evidence/baseline_predictions.jsonl",
            "sha256": path_digest(prediction_snapshot), "rows": len(baseline_preds),
        }
        report.summary["repair_input_snapshot"] = {
            "path": "iteration_evidence/repair_inputs.jsonl", "sha256": path_digest(input_snapshot),
        }
        badcases = build_badcase_records(dossiers, decisions)
        reg_file = Path(registry_path) if registry_path is not None else (req.out_dir.parent / "version_registry.json")
        write_audit_artifacts_and_register(
            out_dir=cand_out,
            report=report,
            badcases=badcases,
            snapshot=snapshot,
            registry_path=reg_file,
        )
        return report
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O2 AI Vigor Iterate CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("iterate", help="Safely process teacher feedback and build CANDIDATE_DIR")
    p.add_argument("--base", required=True, type=Path)
    p.add_argument("--feedback", required=True, type=Path)
    p.add_argument("--input", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--rules-dir", dest="rules_dir", default=None, type=Path)
    p.add_argument("--registry", default=None, type=Path)
    p.add_argument("--max-workers", dest="max_workers", type=int, default=4)
    p.add_argument("--no-llm", dest="no_llm", action="store_true")

    args = parser.parse_args(argv)
    try:
        report = run_iterate(
            base_dir=args.base,
            feedback_path=args.feedback,
            input_path=args.input,
            out_dir=args.out,
            rules_dir=args.rules_dir,
            registry_path=args.registry,
            max_workers=args.max_workers,
            use_deepseek=not args.no_llm,
        )
    except Exception as exc:
        print(f"[iterate ERROR] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
