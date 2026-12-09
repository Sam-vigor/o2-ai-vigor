"""M5: Local zero-regression guard & automatic circuit-breaker fuse (L3).

Pure deterministic. Re-runs infer v6 on affected rules in `CANDIDATE_DIR`, catches any new
error/invalid or non-target flip, and automatically fuses off risky patches down to `defer`.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable

from engine.official import contracts
from iterate.iterate_contracts import (
    BaselineLockSnapshot,
    ProposalDecision,
    RegressionCheckResult,
    SurgicalPatchPlan,
)
from iterate.surgical_patcher import materialize_candidate_dir
from runtime.cli_infer import run_infer_cli


def evaluate_local_regression(
    candidate_dir: Path,
    input_path: Path,
    baseline_preds: dict[str, dict[str, Any]],
    accepted_decisions: list[ProposalDecision],
    work_dir: Path,
    *,
    plans: list[SurgicalPatchPlan] | None = None,
    max_workers: int = 4,
    infer_fn: Callable[..., dict[str, Any]] | None = None,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
) -> RegressionCheckResult:
    """Re-run infer v6 on affected rule units in candidate_dir and compare 1:1 with baseline."""
    tasks = contracts.read_rows(Path(input_path), missing_ok=False)
    tasks_by_uid = {t["audit_unit_id"]: t for t in tasks if isinstance(t, dict) and "audit_unit_id" in t}

    affected_rules: set[tuple[str, str]] = set()
    for p in plans or []:
        affected_rules.add((p.rule_id, p.rule_version))
    for d in accepted_decisions:
        if d.decision == "accept" and d.target_rule_id and d.target_rule_version:
            affected_rules.add((d.target_rule_id, d.target_rule_version))

    accepted_uids = {d.audit_unit_id for d in accepted_decisions if d.decision == "accept"}

    if not affected_rules:
        return RegressionCheckResult(
            passed=True,
            baseline_summary={"total_units": len(tasks_by_uid)},
            candidate_summary={"total_units": len(tasks_by_uid), "mode": "no_change"},
            improved_unit_ids=[],
            regressed_unit_ids=[],
            new_error_unit_ids=[],
            rerun_unit_ids=[],
            carried_over_unit_ids=sorted(tasks_by_uid.keys()),
            notes=["无采纳补丁，候选与基线完全一致"],
        )

    rerun_uids = {
        uid
        for uid, t in tasks_by_uid.items()
        if (str(t.get("rule_id")), str(t.get("rule_version"))) in affected_rules
    }
    carried_uids = sorted(set(tasks_by_uid.keys()) - rerun_uids)

    cand_run_dir = Path(work_dir) / "candidate_run"
    if cand_run_dir.exists():
        shutil.rmtree(cand_run_dir)
    cand_run_dir.mkdir(parents=True, exist_ok=True)
    cand_out_path = cand_run_dir / "predictions.jsonl"

    runner = infer_fn or run_infer_cli
    notes: list[str] = []
    try:
        runner(
            input_path=Path(input_path),
            artifacts_dir=Path(candidate_dir),
            out_path=cand_out_path,
            vlm_client=vlm_client,
            binder_client=binder_client,
            use_deepseek=use_deepseek,
            max_workers=max_workers,
            verify_hashes=True,
            unit_ids=rerun_uids,
        )
    except Exception as exc:  # noqa: BLE001
        return RegressionCheckResult(
            passed=False,
            baseline_summary={"total_units": len(tasks_by_uid)},
            candidate_summary={"error": str(exc)},
            improved_unit_ids=[],
            regressed_unit_ids=sorted(rerun_uids),
            new_error_unit_ids=sorted(rerun_uids),
            rerun_unit_ids=sorted(rerun_uids),
            carried_over_unit_ids=carried_uids,
            notes=[f"候选复跑 infer 失败: {exc}"],
        )

    cand_rows = contracts.read_rows(cand_out_path, missing_ok=True)
    cand_by_uid = {
        r["audit_unit_id"]: r for r in cand_rows if isinstance(r, dict) and "audit_unit_id" in r
    }

    changed_targets: list[str] = []
    regressed: list[str] = []
    new_errors: list[str] = []

    for uid in sorted(rerun_uids):
        task = tasks_by_uid[uid]
        base_p = baseline_preds.get(uid, {})
        cand_p = cand_by_uid.get(uid)

        base_bad = (
            not isinstance(base_p, dict)
            or base_p.get("execution_status") == "error"
            or bool(contracts.prediction_errors(base_p, task))
        )
        cand_bad = (
            not isinstance(cand_p, dict)
            or cand_p.get("execution_status") == "error"
            or bool(contracts.prediction_errors(cand_p, task))
        )
        if cand_bad and not base_bad:
            new_errors.append(uid)
            continue
        if cand_p is None:
            new_errors.append(uid)
            continue

        base_pair = (base_p.get("label"), base_p.get("applicability"))
        cand_pair = (cand_p.get("label"), cand_p.get("applicability"))
        if uid in accepted_uids:
            if cand_pair != base_pair and not cand_bad:
                changed_targets.append(uid)
        else:
            # Conservative zero-regression rule on non-target units in REPAIR_JSONL
            if cand_pair != base_pair:
                regressed.append(uid)

    passed = (len(new_errors) == 0) and (len(regressed) == 0)
    return RegressionCheckResult(
        passed=passed,
        baseline_summary={"total_units": len(tasks_by_uid)},
        candidate_summary={
            "total_units": len(tasks_by_uid),
            "rerun_count": len(rerun_uids),
            "improved_count": None,
            "changed_target_count": len(changed_targets),
            "changed_target_unit_ids": changed_targets,
            "quality_verified": False,
            "regressed_count": len(regressed),
            "new_error_count": len(new_errors),
        },
        improved_unit_ids=[],
        regressed_unit_ids=regressed,
        new_error_unit_ids=new_errors,
        rerun_unit_ids=sorted(rerun_uids),
        carried_over_unit_ids=carried_uids,
        notes=notes + ["本地仅核对变化及协议合法性；无真值不能确认 improved，正式质量以组织方评测为准。"],
    )


def apply_fuse_and_rebuild_if_needed(
    snapshot: BaselineLockSnapshot,
    decisions: list[ProposalDecision],
    plans: list[SurgicalPatchPlan],
    check_result: RegressionCheckResult,
    out_dir: Path,
    work_dir: Path,
    input_path: Path,
    baseline_preds: dict[str, dict[str, Any]],
    *,
    rules_dir: Path | None = None,
    max_workers: int = 4,
    infer_fn: Callable[..., dict[str, Any]] | None = None,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
) -> tuple[list[ProposalDecision], Path, str, str, RegressionCheckResult]:
    """Circuit-breaker loop: fuse off offending patches, downgrade to `defer`, rebuild clean candidate."""
    cur_decisions = list(decisions)
    cur_plans = list(plans)
    cur_out = Path(out_dir)
    cur_check = check_result

    tasks = contracts.read_rows(Path(input_path), missing_ok=False)
    tasks_by_uid = {t["audit_unit_id"]: t for t in tasks if isinstance(t, dict) and "audit_unit_id" in t}
    repair_uids = set(tasks_by_uid.keys())

    # Extract current candidate_sha & action cleanly
    from engine.official.artifact_hash import path_digest

    cur_sha = path_digest(cur_out)
    cur_action = "changed" if cur_plans else "no_change"
    fused_pids: list[str] = []

    for _round in range(max(1, len(cur_plans))):
        if cur_check.passed or not cur_plans:
            break

        bad_uids = set(cur_check.new_error_unit_ids) | set(cur_check.regressed_unit_ids)
        bad_rule_keys = {
            (str(tasks_by_uid[u]["rule_id"]), str(tasks_by_uid[u]["rule_version"]))
            for u in bad_uids
            if u in tasks_by_uid
        }
        # If runner crashed wholesale without attributing specific rule keys, drop all remaining plans
        if not bad_rule_keys:
            bad_rule_keys = {(p.rule_id, p.rule_version) for p in cur_plans}

        kept_plans: list[SurgicalPatchPlan] = []
        dropped_pids: set[str] = set()
        for p in cur_plans:
            if (p.rule_id, p.rule_version) in bad_rule_keys:
                dropped_pids.update(p.packet_ids)
            else:
                kept_plans.append(p)

        if not dropped_pids and cur_plans:
            dropped_pids.update(cur_plans[-1].packet_ids)
            kept_plans = cur_plans[:-1]

        fused_pids.extend(sorted(dropped_pids))
        for dec in cur_decisions:
            if dec.packet_id in dropped_pids and dec.decision == "accept":
                dec.decision = "defer"
                dec.error_category = "regression_fused_defer"
                dec.reason = (
                    f"本地零退化门禁触发熔断（新增异常={len(cur_check.new_error_unit_ids)}, "
                    f"非目标退化={len(cur_check.regressed_unit_ids)}），已自动撤回补丁并降级为 defer。"
                )
                dec.patch_intent = None
                dec.decided_by = "guard"

        cur_plans = kept_plans
        if cur_out.exists():
            shutil.rmtree(cur_out)
        cur_out, cur_sha, cur_action = materialize_candidate_dir(
            snapshot=snapshot,
            plans=cur_plans,
            out_dir=out_dir,
            work_dir=work_dir / f"fuse_{_round}",
            repair_unit_ids=repair_uids,
            rules_dir=rules_dir,
        )
        cur_check = evaluate_local_regression(
            candidate_dir=cur_out,
            input_path=input_path,
            baseline_preds=baseline_preds,
            accepted_decisions=[d for d in cur_decisions if d.decision == "accept"],
            work_dir=work_dir / f"fuse_eval_{_round}",
            plans=cur_plans,
            max_workers=max_workers,
            infer_fn=infer_fn,
            vlm_client=vlm_client,
            binder_client=binder_client,
            use_deepseek=use_deepseek,
        )

    cur_check.fused_packet_ids = fused_pids
    return cur_decisions, cur_out, cur_sha, cur_action, cur_check
