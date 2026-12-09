"""Module 6: Unified `evaluate` CLI entry point & fault-isolated batch plugin dispatcher.

Supports:
  python -m eval_framework.cli_evaluate evaluate --plugin PLUGIN_ID --inputs INPUT_JSONL \
      --outputs PREDICTIONS_JSONL --references REFERENCES_JSONL --out REPORT_JSON
      [--manifest PATH] [--baseline-outputs PATH] [--timeout SEC]

Also supports `--plugin all` to run all enabled plugins in the manifest and write BatchEvalSummary.
Strictly enforces UTF-8 with allow_nan=False and label isolation (L-STRUCT-04).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from engine.official import contracts
from eval_framework.manifest_registry import (
    DEFAULT_MANIFEST_PATH,
    load_plugin_manifest,
    resolve_plugin_entry,
    select_enabled_plugins,
)
from eval_framework.sandbox_runner import (
    make_fault_report,
    run_plugin_isolated,
    snapshot_file_hashes,
    verify_file_hashes_unchanged,
)


def write_strict_json_report(report: dict[str, Any], out_path: Path) -> None:
    """Write UTF-8 JSON report strictly forbidding NaN/Infinity."""
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    p.write_text(text + "\n", encoding="utf-8")


def _build_eval_context(
    inputs_path: Path,
    baseline_outputs_path: Path | None = None,
    use_vlm: bool = False,
    purpose: str = "evaluation",
) -> tuple[dict[str, Any], dict[str, Path | None]]:
    baseline_outputs = None
    if baseline_outputs_path is not None:
        baseline_outputs = contracts.read_rows(Path(baseline_outputs_path), missing_ok=False)

    context = {
        "schema_version": "1.3.1",
        "purpose": purpose,
        "input_dir": str(Path(inputs_path).resolve().parent),
        "baseline_outputs": baseline_outputs,
        "artifact_versions": None,
        "use_vlm": use_vlm,
    }
    watched: dict[str, Path | None] = {
        "inputs": Path(inputs_path).resolve(),
    }
    if baseline_outputs_path is not None:
        watched["baseline_outputs"] = Path(baseline_outputs_path).resolve()
    return context, watched


def run_single_plugin_cli(
    plugin_spec: str,
    inputs_path: Path,
    outputs_path: Path,
    references_path: Path,
    out_path: Path,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    baseline_outputs_path: Path | None = None,
    timeout: float | None = None,
    use_vlm: bool = False,
) -> tuple[dict[str, Any], int]:
    """Run one plugin (by manifest plugin_id or module:func) in an isolated subprocess and write REPORT_JSON."""
    entries = load_plugin_manifest(manifest_path)
    entry = resolve_plugin_entry(plugin_spec, entries)
    if entry is None:
        fault = make_fault_report(
            {"plugin_id": plugin_spec, "plugin_version": "unknown", "input_schema_version": "1.3.1"},
            "plugin_not_found",
            f"Plugin {plugin_spec!r} not found in manifest and is not a valid module:function",
        )
        write_strict_json_report(fault, out_path)
        return fault, 1

    if entry.get("enabled") is False:
        skipped = {
            "plugin_id": entry["plugin_id"],
            "plugin_version": entry["plugin_version"],
            "input_schema_version": entry["input_schema_version"],
            "skipped_disabled": True,
            "metrics": {},
            "diagnostics": [],
            "errors": [],
        }
        write_strict_json_report(skipped, out_path)
        return skipped, 0

    in_p = Path(inputs_path).resolve()
    out_preds_p = Path(outputs_path).resolve()
    ref_p = Path(references_path).resolve()

    try:
        inputs = contracts.read_rows(in_p, missing_ok=False)
        outputs = contracts.read_rows(out_preds_p, missing_ok=True)
        references = contracts.read_rows(ref_p, missing_ok=False)
        context, watched = _build_eval_context(in_p, baseline_outputs_path, use_vlm=use_vlm)
    except (contracts.ContractError, FileNotFoundError, OSError, ValueError) as exc:
        fault = make_fault_report(
            entry,
            "invalid_eval_input_file",
            f"读取或解析输入/预测/参考文件失败: {exc}",
        )
        write_strict_json_report(fault, out_path)
        print(f"[evaluate ERROR] {exc}", file=sys.stderr)
        return fault, 1

    watched["outputs"] = out_preds_p
    watched["references"] = ref_p

    report = run_plugin_isolated(
        entry=entry,
        inputs=inputs,
        outputs=outputs,
        references=references,
        context=context,
        watched_files=watched,
        timeout_override=timeout,
    )
    write_strict_json_report(report, out_path)
    return report, 0


def run_batch_plugins(
    manifest_path: Path,
    inputs_path: Path,
    outputs_path: Path,
    references_path: Path,
    out_dir: Path,
    requested_ids: list[str] | None = None,
    baseline_outputs_path: Path | None = None,
    timeout: float | None = None,
    use_vlm: bool = False,
    summary_out_path: Path | None = None,
) -> dict[str, Any]:
    """Execute enabled plugins in fault-isolated fashion and produce Tray 4 BatchEvalSummary."""
    entries = load_plugin_manifest(manifest_path)
    to_run, skipped_disabled = select_enabled_plugins(entries, requested_ids=requested_ids)

    in_p = Path(inputs_path).resolve()
    out_preds_p = Path(outputs_path).resolve()
    ref_p = Path(references_path).resolve()
    out_dir_p = Path(out_dir)
    out_dir_p.mkdir(parents=True, exist_ok=True)

    try:
        inputs = contracts.read_rows(in_p, missing_ok=False)
        outputs = contracts.read_rows(out_preds_p, missing_ok=True)
        references = contracts.read_rows(ref_p, missing_ok=False)
        context, watched = _build_eval_context(in_p, baseline_outputs_path, use_vlm=use_vlm)
    except (contracts.ContractError, FileNotFoundError, OSError, ValueError) as exc:
        err_summary = {
            "schema_version": "1.3.1",
            "executed_plugins": [],
            "skipped_disabled_plugins": [d["plugin_id"] for d in skipped_disabled],
            "call_counts": {e["plugin_id"]: 0 for e in entries},
            "read_only_audit": {"passed": True, "checked_files": [], "faults": []},
            "reports_by_plugin": {},
            "errors": [{"code": "invalid_eval_input_file", "detail": str(exc)}],
        }
        write_strict_json_report(err_summary, summary_out_path or (out_dir_p / "batch_summary.json"))
        print(f"[evaluate ERROR] {exc}", file=sys.stderr)
        return err_summary

    watched["outputs"] = out_preds_p
    watched["references"] = ref_p

    batch_before_hashes = snapshot_file_hashes(watched)
    reports_by_plugin: dict[str, dict[str, Any]] = {}
    call_counts: dict[str, int] = {}
    executed_plugins: list[str] = []
    skipped_ids: list[str] = []

    for dis in skipped_disabled:
        pid = dis["plugin_id"]
        skipped_ids.append(pid)
        call_counts[pid] = 0

    for entry in to_run:
        pid = entry["plugin_id"]
        call_counts[pid] = 1
        try:
            report = run_plugin_isolated(
                entry=entry,
                inputs=inputs,
                outputs=outputs,
                references=references,
                context=context,
                watched_files=watched,
                timeout_override=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            report = make_fault_report(entry, "plugin_failed", f"Host unexpected dispatch error: {exc}")
        reports_by_plugin[pid] = report
        executed_plugins.append(pid)
        write_strict_json_report(report, out_dir_p / f"{pid}.json")

    disk_faults = verify_file_hashes_unchanged(batch_before_hashes, watched)
    summary = {
        "schema_version": "1.3.1",
        "executed_plugins": executed_plugins,
        "skipped_disabled_plugins": skipped_ids,
        "call_counts": call_counts,
        "read_only_audit": {
            "passed": len(disk_faults) == 0,
            "checked_files": sorted(watched.keys()),
            "faults": disk_faults,
        },
        "reports_by_plugin": reports_by_plugin,
    }
    write_strict_json_report(summary, summary_out_path or (out_dir_p / "batch_summary.json"))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O2 AI Vigor Evaluate CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("evaluate", help="Run evaluation plugin(s) in isolated subprocess")
    p.add_argument("--plugin", required=True, help="plugin_id in manifest, module:function, or 'all'")
    p.add_argument("--inputs", required=True, type=Path)
    p.add_argument("--outputs", required=True, type=Path)
    p.add_argument("--references", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--manifest", default=DEFAULT_MANIFEST_PATH, type=Path)
    p.add_argument("--baseline-outputs", dest="baseline_outputs", default=None, type=Path)
    p.add_argument("--timeout", default=None, type=float)
    p.add_argument("--use-vlm", action="store_true")

    args = parser.parse_args(argv)
    if args.command != "evaluate":
        return 1

    if args.plugin == "all":
        summary = run_batch_plugins(
            manifest_path=args.manifest,
            inputs_path=args.inputs,
            outputs_path=args.outputs,
            references_path=args.references,
            out_dir=args.out.parent,
            baseline_outputs_path=args.baseline_outputs,
            timeout=args.timeout,
            use_vlm=args.use_vlm,
            summary_out_path=args.out,
        )
        print(json.dumps({"executed_plugins": summary["executed_plugins"], "read_only_audit": summary["read_only_audit"]}, ensure_ascii=False))
        return 0 if (summary["read_only_audit"]["passed"] and not summary.get("errors")) else 1

    report, rc = run_single_plugin_cli(
        plugin_spec=args.plugin,
        inputs_path=args.inputs,
        outputs_path=args.outputs,
        references_path=args.references,
        out_path=args.out,
        manifest_path=args.manifest,
        baseline_outputs_path=args.baseline_outputs,
        timeout=args.timeout,
        use_vlm=args.use_vlm,
    )
    print(json.dumps({"plugin_id": report.get("plugin_id"), "errors": report.get("errors"), "metrics": report.get("metrics")}, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
