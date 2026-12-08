"""Standard CLI entry point for the `infer` command (Modules 1-7 end-to-end).

Supports:
  python -m runtime.cli_infer infer --input INPUT_JSONL --artifacts BUILD_DIR --out PREDICTIONS_JSONL
  [--max-workers N] [--no-vlm] [--no-binder] [--skip-hash-verify]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from engine.official import contracts
from runtime.cache import VersionedCache
from runtime.cross_verifier import DeepSeekVisionClient
from runtime.evidence_assembler import assemble_evidence_chain, format_reason_and_code
from runtime.exceptions import AuditRuntimeError
from runtime.guard_and_io import (
    build_error_prediction,
    validate_and_repair_prediction,
    write_strict_jsonl,
)
from runtime.loader import load_and_verify_build_dir, validate_and_resolve_task
from runtime.perception import extract_facts_for_task
from runtime.preflight import run_metadata_preflight
from runtime.sop_executor import execute_rule_sop


def _process_one_task(
    raw_task: dict[str, Any],
    input_dir: Path,
    runtime_bundle: dict[str, Any],
    cache: VersionedCache,
    vlm_client: Any | None,
    binder_client: Any | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run Modules 1 -> 7 on a single task with controlled retry and unified exception funnel."""
    trace_id = f"tr-{uuid.uuid4().hex[:12]}"
    t0 = time.monotonic()
    artifact_version: str | None = None
    artifact_sha256: str | None = None
    fact_graph: dict[str, Any] | None = None
    visual_outputs: list[dict[str, Any]] = []
    verdict: dict[str, Any] | None = None

    for attempt in range(2):
        try:
            task_ctx = validate_and_resolve_task(raw_task, input_dir, runtime_bundle)
            artifact_version = task_ctx["artifact_version"]
            artifact_sha256 = task_ctx["artifact_sha256"]
            cache_key = task_ctx["cache_key"]
            cap_resolver = runtime_bundle["capability_resolver"]

            cached = cache.get(cache_key)
            if cached is not None:
                pred_row = dict(cached["prediction"])
                pred_row["audit_unit_id"] = raw_task["audit_unit_id"]
                pred_row["trace_id"] = trace_id
                pred_row["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 3)
                pred_row = validate_and_repair_prediction(pred_row, raw_task, artifact_version, cached.get("fact_graph"))
                trace_rec = {
                    "trace_id": trace_id,
                    "audit_unit_id": raw_task["audit_unit_id"],
                    "rule_key": task_ctx["rule_key"],
                    "artifact_version": artifact_version,
                    "artifact_sha256": artifact_sha256,
                    "cache_hit": True,
                    "latency_ms": pred_row["latency_ms"],
                    "verdict": cached.get("verdict"),
                    "error_envelope": None,
                }
                return pred_row, trace_rec

            # Module 2: Metadata preflight & short-circuit
            pre = run_metadata_preflight(task_ctx, raw_task, cap_resolver)
            if pre["short_circuit_verdict"] is not None:
                verdict = pre["short_circuit_verdict"]
            else:
                # Module 4: Visual perception + L2 VLM + L3 Fact-Binder (skipped if pure metadata)
                if not pre["skip_vision"]:
                    fact_graph, visual_outputs = extract_facts_for_task(
                        task_ctx=task_ctx,
                        vlm_client=vlm_client,
                        binder_client=binder_client,
                    )
                else:
                    fact_graph = {
                        "audit_unit_id": task_ctx["audit_unit_id"],
                        "rule_key": task_ctx["rule_key"],
                        "materials": [],
                        "cross_verify_logs": [],
                        "ignored_decorations": [],
                        "bound_steps": {},
                        "clarification_facts": {},
                    }
                # Module 5: Rule-agnostic deterministic SOP executor
                verdict = execute_rule_sop(task_ctx, fact_graph, cap_resolver)

            # Module 6: Evidence chain assembly & reason formatting
            evidence = assemble_evidence_chain(verdict, fact_graph, raw_task, cap_resolver)
            reason, reason_code = format_reason_and_code(verdict)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 3)

            pred_row = {
                "audit_unit_id": raw_task["audit_unit_id"],
                "rule_id": raw_task["rule_id"],
                "rule_version": raw_task["rule_version"],
                "execution_status": "completed",
                "label": verdict["label"],
                "applicability": verdict["applicability"],
                "reason_code": reason_code,
                "reason": reason,
                "evidence": evidence,
                "artifact_version": artifact_version,
                "trace_id": trace_id,
                "latency_ms": latency_ms,
                "cost_units": None,
            }

            # Module 7: contracts.py exit gate + bounded self-repair
            pred_row = validate_and_repair_prediction(pred_row, raw_task, artifact_version, fact_graph)
            cache.set(cache_key, {"prediction": pred_row, "verdict": verdict, "fact_graph": fact_graph})

            trace_rec = {
                "trace_id": trace_id,
                "audit_unit_id": raw_task["audit_unit_id"],
                "rule_key": task_ctx["rule_key"],
                "artifact_version": artifact_version,
                "artifact_sha256": artifact_sha256,
                "cache_hit": False,
                "latency_ms": latency_ms,
                "visual_outputs": visual_outputs,
                "fact_graph": fact_graph,
                "verdict": verdict,
                "error_envelope": None,
            }
            return pred_row, trace_rec

        except AuditRuntimeError as exc:
            if exc.retryable and attempt == 0:
                continue
            latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
            err_row, envelope = build_error_prediction(
                raw_task=raw_task,
                exc=exc,
                artifact_version=artifact_version,
                trace_id=trace_id,
                latency_ms=latency_ms,
            )
            trace_rec = {
                "trace_id": trace_id,
                "audit_unit_id": raw_task.get("audit_unit_id"),
                "rule_key": f"{raw_task.get('rule_id')}@{raw_task.get('rule_version')}",
                "artifact_version": err_row["artifact_version"],
                "artifact_sha256": artifact_sha256,
                "cache_hit": False,
                "latency_ms": latency_ms,
                "verdict": verdict,
                "error_envelope": envelope,
            }
            return err_row, trace_rec

        except Exception as exc:
            wrapped = AuditRuntimeError(
                f"未预期运行时异常: {exc}",
                error_code="ERR_UNEXPECTED_RUNTIME",
                stage="infer.cli_infer",
                retryable=False,
                upstream_ref={
                    "rule_key": f"{raw_task.get('rule_id')}@{raw_task.get('rule_version')}",
                    "artifact_sha256": artifact_sha256,
                },
            )
            latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
            err_row, envelope = build_error_prediction(
                raw_task=raw_task,
                exc=wrapped,
                artifact_version=artifact_version,
                trace_id=trace_id,
                latency_ms=latency_ms,
            )
            trace_rec = {
                "trace_id": trace_id,
                "audit_unit_id": raw_task.get("audit_unit_id"),
                "rule_key": f"{raw_task.get('rule_id')}@{raw_task.get('rule_version')}",
                "artifact_version": err_row["artifact_version"],
                "artifact_sha256": artifact_sha256,
                "cache_hit": False,
                "latency_ms": latency_ms,
                "verdict": verdict,
                "error_envelope": envelope,
            }
            return err_row, trace_rec

    raise RuntimeError("Unreachable retry exit")


def run_infer_cli(
    input_path: Path,
    artifacts_dir: Path,
    out_path: Path,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
    max_workers: int = 1,
    verify_hashes: bool = True,
    cache_dir: Path | None = None,
    unit_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Execute full infer pipeline across INPUT_JSONL and write PREDICTIONS_JSONL + .trace.jsonl.

    `unit_ids` optionally restricts execution to a subset of audit_unit_id (additive; default = all).
    """
    in_path = Path(input_path).resolve()
    input_dir = in_path.parent
    out_file = Path(out_path).resolve()
    trace_file = out_file.with_suffix(".trace.jsonl")

    runtime_bundle = load_and_verify_build_dir(Path(artifacts_dir), verify_hashes=verify_hashes)
    tasks = contracts.read_rows(in_path, missing_ok=False)
    if unit_ids is not None:
        tasks = [t for t in tasks if isinstance(t, dict) and t.get("audit_unit_id") in unit_ids]
    cache = VersionedCache(cache_dir=cache_dir)

    if use_deepseek:
        default_ds = DeepSeekVisionClient(model="deepseek-flash")
        if vlm_client is None:
            vlm_client = default_ds
        if binder_client is None:
            binder_client = default_ds

    predictions: list[dict[str, Any]] = [None] * len(tasks)  # type: ignore[list-item]
    traces: list[dict[str, Any]] = [None] * len(tasks)  # type: ignore[list-item]

    if max_workers > 1 and len(tasks) > 1:
        done = 0
        total = len(tasks)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fmap = {
                pool.submit(
                    _process_one_task, task, input_dir, runtime_bundle, cache, vlm_client, binder_client
                ): idx
                for idx, task in enumerate(tasks)
            }
            for fut in concurrent.futures.as_completed(fmap):
                idx = fmap[fut]
                pred, tr = fut.result()
                predictions[idx] = pred
                traces[idx] = tr
                done += 1
                print(
                    f"[infer {done}/{total}] {pred['rule_id']}@{pred['rule_version']} "
                    f"status={pred['execution_status']} label={pred['label']} app={pred['applicability']} ({pred['latency_ms']}ms)",
                    file=sys.stderr,
                    flush=True,
                )
    else:
        for idx, task in enumerate(tasks):
            pred, tr = _process_one_task(task, input_dir, runtime_bundle, cache, vlm_client, binder_client)
            predictions[idx] = pred
            traces[idx] = tr

    write_strict_jsonl(predictions, out_file)
    write_strict_jsonl(traces, trace_file)

    completed_cnt = sum(1 for p in predictions if p["execution_status"] == "completed")
    error_cnt = sum(1 for p in predictions if p["execution_status"] == "error")
    return {
        "input_count": len(tasks),
        "completed_count": completed_cnt,
        "error_count": error_cnt,
        "out_path": str(out_file),
        "trace_path": str(trace_file),
        "cache_stats": cache.stats(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O2 AI Vigor Infer CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inf = sub.add_parser("infer", help="Run audit inference on INPUT_JSONL using BUILD_DIR")
    p_inf.add_argument("--input", required=True, type=Path)
    p_inf.add_argument("--artifacts", required=True, type=Path)
    p_inf.add_argument("--out", required=True, type=Path)
    p_inf.add_argument("--max-workers", dest="max_workers", type=int, default=1)
    p_inf.add_argument("--no-vlm", action="store_true")
    p_inf.add_argument("--no-binder", action="store_true")
    p_inf.add_argument("--skip-hash-verify", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "infer":
        vlm = None if args.no_vlm else DeepSeekVisionClient(model="deepseek-flash")
        binder = None if args.no_binder else DeepSeekVisionClient(model="deepseek-flash")
        summary = run_infer_cli(
            input_path=args.input,
            artifacts_dir=args.artifacts,
            out_path=args.out,
            vlm_client=vlm,
            binder_client=binder,
            use_deepseek=False,
            max_workers=args.max_workers,
            verify_hashes=not args.skip_hash_verify,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
