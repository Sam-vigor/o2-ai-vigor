"""Standard CLI entry point for the `build` command (Modules 1-6 end-to-end).

Supports:
  python -m builder.cli_build build --rules RULES_JSONL --config CONFIG_JSON --out BUILD_DIR
  [--resume-job JOB_ID] [--prev-build PREV_BUILD_DIR] [--max-workers N] [--activate]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from builder.dag_manager import (
    build_dependency_graph,
    compute_impact_analysis,
    compute_version_diffs,
    reuse_unchanged_rule,
)
from builder.job_store import BuildJobStore
from builder.packager import export_ledger_60, seal_build_directory
from builder.policy_builder import (
    assemble_compiled_rule_artifact,
    derive_rule_build_policy,
    load_global_governance_policy,
)
from builder.rule_loader import load_rules_with_isolation
from builder.sop_compiler import DeepSeekClient, compile_sop_with_agent
from builder.sop_validator import extract_runtime_dependencies
from builder.version_manager import VersionRegistry
from engine.capabilities import export_capability_catalog
from engine.official.artifact_hash import path_digest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CAP_DIR = REPO_ROOT / "engine" / "capabilities"
DEFAULT_GOV_PATH = REPO_ROOT / "builder" / "default_governance.json"


def _compile_one_rule(
    pkt: dict[str, Any],
    general_text: str,
    supplement_text: str,
    capability_catalog: list[dict[str, Any]],
    global_policy: dict[str, Any],
    llm_client: Any,
    out_dir: Path,
    max_retries: int,
    fallback_llm_client: Any | None = None,
) -> dict[str, Any]:
    """Compile, validate, assemble, and persist a single rule artifact + trace."""
    rid = pkt["rule_id"]
    rver = pkt["rule_version"]
    rule_key = f"{rid}@{rver}"
    t0 = time.monotonic()

    payload, traces, errors = compile_sop_with_agent(
        rule_packet=pkt,
        general_text=general_text,
        supplement_text=supplement_text,
        capability_catalog=capability_catalog,
        llm_client=llm_client,
        max_retries=max_retries,
        fallback_llm_client=fallback_llm_client,
    )
    elapsed = round(time.monotonic() - t0, 4)

    traces_dir = out_dir / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    trace_rel = f"traces/{rule_key}.trace.json"
    (out_dir / trace_rel).write_text(
        json.dumps(
            {
                "rule_id": rid,
                "rule_version": rver,
                "source_sha256": pkt["source_sha256"],
                "passed": payload is not None,
                "build_seconds": elapsed,
                "call_count": len(traces),
                "errors": errors,
                "attempts": traces,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    if payload is None:
        return {
            "ok": False,
            "rule_key": rule_key,
            "rule_id": rid,
            "rule_version": rver,
            "status": "failed",
            "trace_path": trace_rel,
            "build_seconds": elapsed,
            "call_count": len(traces),
            "error_code": "sop_compile_validation_failed",
            "error_step": "compile_sop_with_agent",
            "error_message": "; ".join(errors),
        }

    deps = extract_runtime_dependencies(payload["sop"], capability_catalog)
    build_policy = derive_rule_build_policy(
        pkt, payload["sop"], deps, capability_catalog, global_policy
    )
    artifact = assemble_compiled_rule_artifact(
        rule_packet=pkt,
        source_quotes=payload["source_quotes"],
        sop_payload=payload["sop"],
        build_policy=build_policy,
        dependencies=deps,
    )

    rules_dir = out_dir / "engine" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    art_path = rules_dir / f"{rule_key}.json"
    art_path.write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    art_sha = path_digest(art_path)

    return {
        "ok": True,
        "rule_key": rule_key,
        "rule_id": rid,
        "rule_version": rver,
        "status": "built",
        "artifact": artifact,
        "artifact_version": artifact["artifact"]["version"],
        "artifact_sha256": art_sha,
        "trace_path": trace_rel,
        "shared_capabilities": build_policy["atomic_capabilities"],
        "build_seconds": elapsed,
        "call_count": len(traces),
        "manual_edit_count": 0,
    }


def run_build_cli(
    rules: Path,
    config: Path,
    out: Path,
    resume_job_id: str | None = None,
    prev_build_dir: Path | None = None,
    state_db: Path | None = None,
    registry_path: Path | None = None,
    capabilities_dir: Path | None = None,
    llm_client: Any | None = None,
    max_workers: int = 1,
    max_retries: int = 2,
    activate: bool = False,
) -> dict[str, Any]:
    """Execute full or incremental/resumed build pipeline (M1 -> M6)."""
    out_dir = Path(out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if resume_job_id is None:
        for stale_sub in ("engine/rules", "traces"):
            stale_dir = out_dir / stale_sub
            if stale_dir.is_dir():
                shutil.rmtree(stale_dir, ignore_errors=True)

    cap_dir = Path(capabilities_dir).resolve() if capabilities_dir else DEFAULT_CAP_DIR
    cfg_data = json.loads(Path(config).read_text(encoding="utf-8"))
    general_text = str(cfg_data.get("general", ""))
    supplement_text = str(cfg_data.get("supplement", ""))
    global_policy = load_global_governance_policy(cfg_data, DEFAULT_GOV_PATH)

    # Layer 1: Export deterministic capability catalog & hashes
    capability_catalog = export_capability_catalog(cap_dir, out_path=cap_dir / "cap_registry.json")

    # Module 6: Load rules with line-level fault isolation
    valid_packets, import_errors = load_rules_with_isolation(
        Path(rules), general_text=general_text, supplement_text=supplement_text
    )
    (out_dir / "import_errors.json").write_text(
        json.dumps(import_errors, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # External state store & version registry (outside BUILD_DIR so hash stays pure)
    state_root = out_dir.parent / ".o2_state"
    store = BuildJobStore(state_db or (state_root / "build_state.db"))
    registry = VersionRegistry(registry_path or (state_root / "version_registry.json"))

    try:
        # Module 5: Impact analysis against previous build if provided
        prev_dag = None
        prev_rules_dir = None
        parent_sha256 = None
        if prev_build_dir is not None:
            pdir = Path(prev_build_dir).resolve()
            dag_file = pdir / "build_dag.json"
            if dag_file.is_file():
                prev_dag = json.loads(dag_file.read_text(encoding="utf-8"))
                prev_rules_dir = pdir / "engine" / "rules"
                parent_sha256 = path_digest(pdir)

        impact = compute_impact_analysis(
            prev_dag=prev_dag,
            curr_rule_packets=valid_packets,
            curr_capability_catalog=capability_catalog,
            prev_rules_dir=prev_rules_dir,
        )
        reused_set = set(impact.get("reused_rules", []))

        # Module 6: Create or resume build job
        job_id, todo_packets = store.create_or_resume_job(resume_job_id, valid_packets, out_dir)
        todo_keys = {f"{p['rule_id']}@{p['rule_version']}" for p in todo_packets}

        compiled_artifacts: list[dict[str, Any]] = []
        compiled_records: list[dict[str, Any]] = []
        failed_records: list[dict[str, Any]] = []

        # 1. Load already-completed items from resumed job
        existing_items = store.get_job_items(job_id)
        for pkt in valid_packets:
            rkey = f"{pkt['rule_id']}@{pkt['rule_version']}"
            if rkey not in todo_keys:
                art_file = out_dir / "engine" / "rules" / f"{rkey}.json"
                if art_file.is_file():
                    art = json.loads(art_file.read_text(encoding="utf-8"))
                    compiled_artifacts.append(art)
                    item = existing_items[rkey]
                    compiled_records.append(
                        {
                            "rule_id": pkt["rule_id"],
                            "rule_version": pkt["rule_version"],
                            "artifact_version": art["artifact"]["version"],
                            "artifact_sha256": path_digest(art_file),
                            "status": item["status"],
                        }
                    )

        # 2. Reuse unaffected rules from prev_build_dir
        compile_queue: list[dict[str, Any]] = []
        for pkt in todo_packets:
            rkey = f"{pkt['rule_id']}@{pkt['rule_version']}"
            if prev_build_dir is not None and rkey in reused_set:
                t0 = time.monotonic()
                reused = reuse_unchanged_rule(rkey, Path(prev_build_dir), out_dir)
                elapsed = round(time.monotonic() - t0, 4)
                art = reused["artifact"]
                compiled_artifacts.append(art)
                trace_rel = f"traces/{rkey}.trace.json"
                (out_dir / "traces").mkdir(parents=True, exist_ok=True)
                prev_trace_payload = None
                prev_trace_file = Path(prev_build_dir) / trace_rel
                if prev_trace_file.is_file():
                    try:
                        prev_trace_payload = json.loads(prev_trace_file.read_text(encoding="utf-8"))
                    except Exception:
                        prev_trace_payload = None
                reuse_trace: dict[str, Any] = {
                    "rule_id": pkt["rule_id"],
                    "rule_version": pkt["rule_version"],
                    "reused": True,
                    "reused_from": Path(prev_build_dir).name,
                    "artifact_sha256": reused["artifact_sha256"],
                    "reuse_seconds": elapsed,
                    "build_seconds": elapsed,
                }
                if isinstance(prev_trace_payload, dict):
                    orig = prev_trace_payload.get("original_compile_trace") or prev_trace_payload
                    reuse_trace["original_compile_trace"] = orig
                    if isinstance(orig, dict) and isinstance(orig.get("build_seconds"), (int, float)):
                        reuse_trace["original_compile_seconds"] = orig["build_seconds"]
                (out_dir / trace_rel).write_text(
                    json.dumps(reuse_trace, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                store.update_rule_state(
                    job_id,
                    rkey,
                    "reused",
                    {
                        "artifact_version": art["artifact"]["version"],
                        "artifact_sha256": reused["artifact_sha256"],
                        "trace_path": trace_rel,
                        "shared_capabilities": art.get("build_policy", {}).get("atomic_capabilities", []),
                        "build_seconds": elapsed,
                        "call_count": 0,
                        "manual_edit_count": 0,
                    },
                )
                compiled_records.append(
                    {
                        "rule_id": pkt["rule_id"],
                        "rule_version": pkt["rule_version"],
                        "artifact_version": art["artifact"]["version"],
                        "artifact_sha256": reused["artifact_sha256"],
                        "status": "reused",
                    }
                )
            else:
                compile_queue.append(pkt)

        # 3. Compile remaining rules (supports concurrent workers & Plan A fast-first + fallback)
        if compile_queue:
            if llm_client is not None:
                client = llm_client
                fallback_client = None
            else:
                client = DeepSeekClient(role="build", runtime_config=global_policy)
                fb_candidate = DeepSeekClient(role="build_fallback", runtime_config=global_policy)
                fallback_client = fb_candidate if fb_candidate.model != client.model else None
            for pkt in compile_queue:
                store.update_rule_state(job_id, f"{pkt['rule_id']}@{pkt['rule_version']}", "running")

            def _worker(pkt_item: dict[str, Any]) -> dict[str, Any]:
                return _compile_one_rule(
                    pkt=pkt_item,
                    general_text=general_text,
                    supplement_text=supplement_text,
                    capability_catalog=capability_catalog,
                    global_policy=global_policy,
                    llm_client=client,
                    out_dir=out_dir,
                    max_retries=max_retries,
                    fallback_llm_client=fallback_client,
                )

            def _record_result(res: dict[str, Any]) -> None:
                rkey = res["rule_key"]
                if res["ok"]:
                    compiled_artifacts.append(res["artifact"])
                    compiled_records.append(res)
                    store.update_rule_state(job_id, rkey, "built", res)
                else:
                    failed_records.append(res)
                    store.update_rule_state(job_id, rkey, "failed", res)

            if max_workers > 1 and len(compile_queue) > 1:
                total_q = len(compile_queue)
                done_q = 0
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                    future_map = {pool.submit(_worker, p): p for p in compile_queue}
                    for fut in concurrent.futures.as_completed(future_map):
                        res = fut.result()
                        _record_result(res)
                        done_q += 1
                        print(
                            f"[build {done_q}/{total_q}] {res['rule_key']} -> {res['status']} ({res['build_seconds']}s)",
                            file=sys.stderr,
                            flush=True,
                        )
            else:
                for p in compile_queue:
                    _record_result(_worker(p))

        # Module 5: Write build_dag.json and enriched impact_analysis.json
        dag = build_dependency_graph(
            compiled_artifacts=compiled_artifacts,
            capability_catalog=capability_catalog,
            rules_dir=out_dir / "engine" / "rules",
        )
        (out_dir / "build_dag.json").write_text(
            json.dumps(dag, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        impact["version_diffs"] = compute_version_diffs(compiled_artifacts)
        (out_dir / "impact_analysis.json").write_text(
            json.dumps(impact, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        # Module 6: Export 60-row CSV ledger
        all_job_items = store.get_job_items(job_id)
        export_ledger_60(all_job_items, out_dir / "ledger_60.csv")

        # Module 6: Two-phase self-reference-free seal
        seal_res = seal_build_directory(
            build_dir=out_dir,
            compiled_records=compiled_records,
            capabilities_dir=cap_dir,
            runtime_config={
                "model_and_tool_config": global_policy["model_and_tool_config"],
                "evaluation_plugins": global_policy["evaluation_plugins"],
                "quality_gates": global_policy["quality_gates"],
            },
        )
        root_sha256 = seal_res["root_sha256"]

        job_status = "completed" if not failed_records else "completed_with_errors"
        store.finalize_job(
            job_id,
            job_status,
            {
                "root_sha256": root_sha256,
                "built_count": len(compiled_records),
                "failed_count": len(failed_records),
                "import_error_count": len(import_errors),
            },
        )

        release = registry.register_build_release(
            build_dir=out_dir,
            root_sha256=root_sha256,
            parent_sha256=parent_sha256,
            note=f"job_id={job_id}, mode={impact['mode']}",
        )
        if activate:
            registry.activate_version(release["version_id"])
        store.record_artifact_version(
            version_id=release["version_id"],
            build_dir=out_dir,
            root_sha256=root_sha256,
            parent_sha256=parent_sha256,
            is_active=activate,
            note=release["note"],
        )

        return {
            "job_id": job_id,
            "status": job_status,
            "out_dir": str(out_dir),
            "version_id": release["version_id"],
            "root_sha256": root_sha256,
            "valid_rules_count": len(valid_packets),
            "compiled_count": len(compiled_records),
            "reused_count": sum(1 for r in compiled_records if r.get("status") == "reused"),
            "failed_count": len(failed_records),
            "import_errors": import_errors,
            "impact_analysis": impact,
        }
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O2 AI Vigor Build CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Compile rules into a sealed BUILD_DIR")
    p_build.add_argument("--rules", required=True, type=Path)
    p_build.add_argument("--config", required=True, type=Path)
    p_build.add_argument("--out", required=True, type=Path)
    p_build.add_argument("--resume-job", dest="resume_job", default=None)
    p_build.add_argument("--prev-build", dest="prev_build", type=Path, default=None)
    p_build.add_argument("--max-workers", dest="max_workers", type=int, default=1)
    p_build.add_argument("--max-retries", dest="max_retries", type=int, default=2)
    p_build.add_argument("--activate", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "build":
        try:
            summary = run_build_cli(
                rules=args.rules,
                config=args.config,
                out=args.out,
                resume_job_id=args.resume_job,
                prev_build_dir=args.prev_build,
                max_workers=args.max_workers,
                max_retries=args.max_retries,
                activate=args.activate,
            )
        except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError) as exc:
            print(f"[build ERROR] {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["failed_count"] == 0 else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
