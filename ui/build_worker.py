"""Standalone OS subprocess worker executing real `builder.cli_build` per item.

Supports:
- Real OS pid registration in SQLite jobs table (P-TASK-04)
- Incremental per-item progress updates (`built`, `skipped_reused`, `failed`) (P-TASK-05/06)
- Safe crash recovery & resumption skipping already completed items (P-TASK-11)
- Sealing the final output directory into a verified BUILD_DIR & registering version (P-TASK-13/14/16)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from builder.dag_manager import build_dependency_graph, compute_version_diffs
from builder.packager import export_ledger_60, seal_build_directory
from builder.policy_builder import load_global_governance_policy
from builder.version_manager import VersionRegistry
from engine.capabilities import export_capability_catalog
from engine.official.artifact_hash import path_digest
from ui.state_store import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GOV_PATH = REPO_ROOT / "builder" / "default_governance.json"
DEFAULT_CAP_DIR = REPO_ROOT / "engine" / "capabilities"
DEFAULT_GENERAL_MD = REPO_ROOT / "iterate" / "authority" / "general.md"
DEFAULT_SUPP_MD = REPO_ROOT / "iterate" / "authority" / "supplement.md"


def _ensure_build_config(config_path: Path) -> Path:
    if config_path.is_file():
        return config_path
    config_path.parent.mkdir(parents=True, exist_ok=True)
    gov = json.loads(DEFAULT_GOV_PATH.read_text(encoding="utf-8"))
    general_text = DEFAULT_GENERAL_MD.read_text(encoding="utf-8") if DEFAULT_GENERAL_MD.is_file() else ""
    supp_text = DEFAULT_SUPP_MD.read_text(encoding="utf-8") if DEFAULT_SUPP_MD.is_file() else ""
    cfg = dict(gov)
    cfg["general"] = general_text
    cfg["supplement"] = supp_text
    config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return config_path


def _extract_failure_detail(
    item_out_dir: Path, stdout_text: str, stderr_text: str, returncode: int
) -> tuple[str, str]:
    trace_dir = item_out_dir / "traces"
    if trace_dir.is_dir():
        for tp in trace_dir.glob("*.trace.json"):
            try:
                tr = json.loads(tp.read_text(encoding="utf-8"))
                errs = tr.get("errors")
                if not errs and isinstance(tr.get("attempts"), list):
                    for att in reversed(tr["attempts"]):
                        if isinstance(att, dict) and att.get("validation_errors"):
                            errs = att["validation_errors"]
                            break
                if errs:
                    return "BUILD_COMPILE_ERROR", f"规则编译校验失败: {'; '.join(str(x) for x in errs)}"
            except Exception:
                pass
    imp_err_file = item_out_dir / "import_errors.json"
    if imp_err_file.is_file():
        try:
            imp_errs = json.loads(imp_err_file.read_text(encoding="utf-8"))
            if imp_errs:
                return str(imp_errs[0].get("error_code", "BUILD_RULE_INVALID")), str(
                    imp_errs[0].get("reason", "规则格式错误")
                )
        except Exception:
            pass
    detail = (stderr_text or stdout_text or f"build subprocess exited with code {returncode}").strip()
    return "BUILD_SUBPROCESS_FAILED", detail[:500]


def _seal_job_bundle(
    *,
    job_id: str,
    job_out_dir: Path,
    built_items: list[dict[str, Any]],
    store: StateStore,
    prev_build_dir: Path | None,
    config_path: Path,
    elapsed_by_key: dict[str, float] | None = None,
) -> tuple[str | None, str | None]:
    """Assemble per-item compiled rules into a unified sealed BUILD_DIR and register version."""
    rules_dir = job_out_dir / "engine" / "rules"
    traces_dir = job_out_dir / "traces"
    rules_dir.mkdir(parents=True, exist_ok=True)
    traces_dir.mkdir(parents=True, exist_ok=True)

    compiled_artifacts: list[dict[str, Any]] = []
    compiled_records: list[dict[str, Any]] = []
    ledger_records: dict[str, dict[str, Any]] = {}

    for it in built_items:
        art_file_str = it.get("artifact_path")
        if not art_file_str:
            continue
        art_src = Path(art_file_str)
        if not art_src.is_file():
            continue
        rkey = f"{it['rule_id']}@{it['rule_version']}"
        art_dst = rules_dir / f"{rkey}.json"
        if art_src.resolve() != art_dst.resolve():
            shutil.copy2(art_src, art_dst)
        art_obj = json.loads(art_dst.read_text(encoding="utf-8"))
        art_sha = path_digest(art_dst)
        compiled_artifacts.append(art_obj)

        # Copy trace if present
        item_trace = art_src.parent.parent.parent / "traces" / f"{rkey}.trace.json"
        trace_rel = f"traces/{rkey}.trace.json"
        dst_trace = traces_dir / f"{rkey}.trace.json"
        if item_trace.is_file() and item_trace.resolve() != dst_trace.resolve():
            shutil.copy2(item_trace, dst_trace)

        measured_sec: float | None = None
        if dst_trace.is_file():
            try:
                tr_obj = json.loads(dst_trace.read_text(encoding="utf-8"))
                raw_sec = tr_obj.get("build_seconds")
                if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool):
                    measured_sec = round(float(raw_sec), 4)
            except Exception:
                pass
        if measured_sec is None and elapsed_by_key and rkey in elapsed_by_key:
            measured_sec = round(float(elapsed_by_key[rkey]), 4)

        compiled_records.append(
            {
                "rule_id": it["rule_id"],
                "rule_version": it["rule_version"],
                "artifact_version": art_obj["artifact"]["version"],
                "artifact_sha256": art_sha,
                "status": "reused" if it["status"] == "skipped_reused" else "built",
            }
        )
        ledger_records[rkey] = {
            "rule_id": it["rule_id"],
            "rule_version": it["rule_version"],
            "build_status": "reused" if it["status"] == "skipped_reused" else "built",
            "artifact_version": art_obj["artifact"]["version"],
            "artifact_sha256": art_sha,
            "trace_path": trace_rel,
            "shared_capabilities": art_obj.get("build_policy", {}).get("atomic_capabilities", []),
            "build_seconds": measured_sec,
            "manual_edit_count": 0,
        }

    if not compiled_records:
        return None, None

    cfg_data = json.loads(config_path.read_text(encoding="utf-8"))
    global_policy = load_global_governance_policy(cfg_data, DEFAULT_GOV_PATH)
    cap_catalog = export_capability_catalog(DEFAULT_CAP_DIR, out_path=DEFAULT_CAP_DIR / "cap_registry.json")
    dag = build_dependency_graph(
        compiled_artifacts=compiled_artifacts,
        capability_catalog=cap_catalog,
        rules_dir=rules_dir,
    )
    (job_out_dir / "build_dag.json").write_text(
        json.dumps(dag, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    impact = {
        "schema_version": "1.0",
        "mode": "ui_worker_build",
        "job_id": job_id,
        "version_diffs": compute_version_diffs(compiled_artifacts),
    }
    (job_out_dir / "impact_analysis.json").write_text(
        json.dumps(impact, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    export_ledger_60(ledger_records, job_out_dir / "ledger_60.csv")

    # Remove per-item scratch workdir before sealing so sealed dir matches official hash spec
    scratch = job_out_dir / "_items_scratch"
    if scratch.is_dir():
        shutil.rmtree(scratch, ignore_errors=True)

    seal_res = seal_build_directory(
        build_dir=job_out_dir,
        compiled_records=compiled_records,
        capabilities_dir=DEFAULT_CAP_DIR,
        runtime_config={
            "model_and_tool_config": global_policy["model_and_tool_config"],
            "evaluation_plugins": global_policy["evaluation_plugins"],
            "quality_gates": global_policy["quality_gates"],
        },
    )
    root_sha256 = seal_res["root_sha256"]
    parent_sha = None
    if prev_build_dir is not None and prev_build_dir.is_dir():
        try:
            parent_sha = path_digest(prev_build_dir)
        except Exception:
            parent_sha = None

    reg_path = store.db_path.parent / "version_registry.json"
    registry = VersionRegistry(reg_path)
    release = registry.register_build_release(
        build_dir=job_out_dir,
        root_sha256=root_sha256,
        parent_sha256=parent_sha,
        note=f"ui_job={job_id}",
    )
    store.upsert_version(
        version_id=release["version_id"],
        version_label=f"build-{job_id[:12]} ({release['version_id']})",
        artifact_dir=str(job_out_dir),
        artifact_sha256=root_sha256,
        parent_artifact_sha256=parent_sha,
        source_type="build",
        activate=False,
    )
    return release["version_id"], root_sha256


def run_worker(
    *,
    db_path: Path,
    job_id: str,
    out_dir: Path,
    prev_build_dir: Path | None = None,
    step_delay_ms: int = 0,
) -> int:
    """Execute all pending items for job_id sequentially using real `builder.cli_build`."""
    store = StateStore(db_path)
    try:
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        store.update_job(job_id, pid=os.getpid(), status="running", artifact_dir=str(out_dir))

        job = store.get_job(job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        config = json.loads(job.get("config_json") or "{}")
        if prev_build_dir is None and config.get("prev_build_dir"):
            prev_build_dir = Path(config["prev_build_dir"])
        if step_delay_ms <= 0 and config.get("step_delay_ms"):
            step_delay_ms = int(config["step_delay_ms"])
        raw_timeout = config.get("item_timeout_seconds") or os.environ.get("O2_BUILD_ITEM_TIMEOUT_SEC")
        try:
            item_timeout = float(raw_timeout) if raw_timeout is not None else 300.0
        except (TypeError, ValueError):
            item_timeout = 300.0

        scratch_dir = out_dir / "_items_scratch"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        build_cfg = _ensure_build_config(scratch_dir / "worker_build_config.json")
        elapsed_by_key: dict[str, float] = {}

        items = store.get_job_items(job_id)
        for item in items:
            if item["status"] in ("built", "skipped_reused"):
                # P-TASK-11: strictly preserve already built items on resume
                continue

            item_id = item["item_id"]
            rid = item["rule_id"]
            rver = item["rule_version"]
            rkey = f"{rid}@{rver}"

            store.update_job_item_and_recount(job_id, item_id, status="running")

            if step_delay_ms > 0:
                time.sleep(step_delay_ms / 1000.0)

            rule_row = store.get_rule(rid, rver)
            if rule_row is None:
                store.update_job_item_and_recount(
                    job_id,
                    item_id,
                    status="failed",
                    error_code="BUILD_RULE_NOT_FOUND",
                    error_reason=f"规则库中未找到 {rkey}",
                )
                continue

            raw_obj = json.loads(rule_row.get("raw_json") or "{}")
            # Guard intentionally invalid/unbuildable rules cleanly
            if raw_obj.get("force_build_fail") or len(str(rule_row["raw_text"]).strip()) < 5:
                err_code = str(raw_obj.get("force_error_code") or "BUILD_COMPILE_ERROR")
                err_msg = str(
                    raw_obj.get("force_error_reason")
                    or f"规则 {rkey} 原文不完整或标记为无法编译"
                )
                store.update_job_item_and_recount(
                    job_id,
                    item_id,
                    status="failed",
                    error_code=err_code,
                    error_reason=err_msg,
                )
                continue

            safe_key = rkey.replace("/", "_").replace("\\", "_")
            item_work = scratch_dir / safe_key
            item_out = item_work / "out"
            item_rules = item_work / "rules.jsonl"
            item_work.mkdir(parents=True, exist_ok=True)
            rule_pkt = {
                "rule_id": rid,
                "version": rver,
                "title": rule_row["title"],
                "rule_text": rule_row["raw_text"],
            }
            if isinstance(raw_obj, dict):
                for extra_k in (
                    "required_metadata",
                    "material_role_candidates",
                    "required_task_fields",
                    "rule_family_id",
                    "rule_family",
                ):
                    if extra_k in raw_obj:
                        rule_pkt[extra_k] = raw_obj[extra_k]
            item_rules.write_text(json.dumps(rule_pkt, ensure_ascii=False) + "\n", encoding="utf-8")

            cmd = [
                sys.executable,
                "-m",
                "builder.cli_build",
                "build",
                "--rules",
                str(item_rules),
                "--config",
                str(build_cfg),
                "--out",
                str(item_out),
            ]
            if prev_build_dir is not None and Path(prev_build_dir).is_dir():
                cmd.extend(["--prev-build", str(Path(prev_build_dir).resolve())])

            item_t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=item_timeout,
                )
            except subprocess.TimeoutExpired:
                item_elapsed = round(time.monotonic() - item_t0, 4)
                elapsed_by_key[rkey] = item_elapsed
                store.update_job_item_and_recount(
                    job_id,
                    item_id,
                    status="failed",
                    error_code="BUILD_TIMEOUT",
                    error_reason=f"规则 {rkey} 构建子进程超时（>{item_timeout}s）",
                )
                continue

            item_elapsed = round(time.monotonic() - item_t0, 4)
            elapsed_by_key[rkey] = item_elapsed

            expected_art = item_out / "engine" / "rules" / f"{rkey}.json"
            if proc.returncode == 0 and expected_art.is_file():
                # Persist compiled artifact into stable job_out_dir/engine/rules so scratch cleanup won't delete it
                final_rules_dir = out_dir / "engine" / "rules"
                final_traces_dir = out_dir / "traces"
                final_rules_dir.mkdir(parents=True, exist_ok=True)
                final_traces_dir.mkdir(parents=True, exist_ok=True)
                final_art = final_rules_dir / f"{rkey}.json"
                shutil.copy2(expected_art, final_art)
                src_trace = item_out / "traces" / f"{rkey}.trace.json"
                if src_trace.is_file():
                    shutil.copy2(src_trace, final_traces_dir / f"{rkey}.trace.json")

                item_status = "built"
                try:
                    summary = json.loads(proc.stdout)
                    if summary.get("reused_count", 0) > 0:
                        item_status = "skipped_reused"
                except Exception:
                    pass

                store.update_job_item_and_recount(
                    job_id,
                    item_id,
                    status=item_status,
                    artifact_path=str(final_art),
                )
            else:
                err_code, err_reason = _extract_failure_detail(
                    item_out, proc.stdout, proc.stderr, proc.returncode
                )
                store.update_job_item_and_recount(
                    job_id,
                    item_id,
                    status="failed",
                    error_code=err_code,
                    error_reason=err_reason,
                )

        # Finalize job status & seal bundle when there are built artifacts
        final_items = store.get_job_items(job_id)
        built_items = [it for it in final_items if it["status"] in ("built", "skipped_reused")]
        failed_items = [it for it in final_items if it["status"] == "failed"]

        version_id, root_sha = _seal_job_bundle(
            job_id=job_id,
            job_out_dir=out_dir,
            built_items=built_items,
            store=store,
            prev_build_dir=prev_build_dir,
            config_path=build_cfg,
            elapsed_by_key=elapsed_by_key,
        )

        if not failed_items and built_items:
            final_status = "completed"
        elif built_items and failed_items:
            final_status = "partial_failed"
        else:
            final_status = "failed"

        store.update_job(
            job_id,
            status=final_status,
            target_version_id=version_id,
            artifact_sha256=root_sha,
            completed_count=len(built_items),
            failed_count=len(failed_items),
        )
        return 0 if not failed_items else 1
    except Exception as exc:
        try:
            store.update_job(job_id, status="failed")
        except Exception:
            pass
        print(f"[build_worker ERROR] job_id={job_id}: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O2 UI Background Build Worker")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--prev-build", default=None, type=Path)
    parser.add_argument("--step-delay-ms", default=0, type=int)
    args = parser.parse_args(argv)
    return run_worker(
        db_path=args.db,
        job_id=args.job_id,
        out_dir=args.out_dir,
        prev_build_dir=args.prev_build,
        step_delay_ms=args.step_delay_ms,
    )


if __name__ == "__main__":
    sys.exit(main())
