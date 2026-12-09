"""Module 5: Annotate CLI — contract gate, failure isolation, and three-file delivery.

  python -m runtime.annotate.cli_annotate annotate --input INPUT_JSONL --targets TARGETS_JSONL \
      --artifacts BUILD_DIR --out ANNOTATIONS_JSONL [--skip-hash-verify]

Pipeline (strict module hand-off, reusing build + infer):
  M1 context_loader  -> global label from infer (dedup per audit_unit_id) + upstream error interception
  M2 som_pool        -> per (material_id, page_index) SoM candidate pool (cached, reuses runtime/vision)
  M3 grounding_agent -> VLM selects candidate + transcribes (ONLY agent point)
  M4 status_verifier -> deterministic normalization + single-target status
  M5 (this file)     -> official contracts.annotation_errors gate + .errors.json / .trace.jsonl
Pure deterministic except M3. Upstream/runtime failures are NEVER faked as `unreadable`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from engine.capabilities import resolve_capability
from engine.official import contracts
from runtime.annotate.context_loader import (
    load_and_validate_targets,
    make_annotation_error_record,
    resolve_unit_infer_contexts,
)
from runtime.annotate.grounding_agent import ground_target_with_som
from runtime.annotate.som_pool import build_som_candidate_pool
from runtime.annotate.status_verifier import normalize_annotation_value, verify_target_status
from runtime.cross_verifier import DeepSeekVisionClient
from runtime.exceptions import AuditRuntimeError, InputContractError, OutputContractError
from runtime.guard_and_io import write_strict_jsonl
from runtime.vision.media_io import load_material_image
from runtime.vision.pipeline import run_visual_toolbox

ANNOTATE_VISION_TOOLS = {"ocr", "occlusion", "label_box", "geometry", "matrix"}


def validate_and_finalize_annotation(
    draft: dict[str, Any],
    value: str | None,
    status: str,
    target_row: dict[str, Any],
    unit_ctx: dict[str, Any],
) -> dict[str, Any]:
    """Assemble the strict 8-field AnnotationRow and pass it through the official contract gate."""
    row = {
        "annotation_id": target_row["annotation_id"],
        "audit_unit_id": target_row["audit_unit_id"],
        "material_id": target_row["material_id"],
        "page_index": target_row["page_index"],
        "value": None if status == "unreadable" else value,
        "status": status,
        "label": unit_ctx["global_label"],
        "bbox": [float(x) for x in draft["resolved_bbox"]],
    }
    errs = contracts.annotation_errors(row, target_row, unit_ctx["raw_task"])
    if errs == ["annotation_bbox"]:
        # Bounded 1x deterministic self-repair: clamp only geometry, never touch value/status/label
        b = [min(1.0, max(0.0, float(x))) for x in row["bbox"]]
        if b[2] <= b[0]:
            b[2] = min(1.0, b[0] + 1e-3)
            b[0] = min(b[0], b[2] - 1e-3)
        if b[3] <= b[1]:
            b[3] = min(1.0, b[1] + 1e-3)
            b[1] = min(b[1], b[3] - 1e-3)
        row["bbox"] = [round(x, 6) for x in b]
        errs = contracts.annotation_errors(row, target_row, unit_ctx["raw_task"])
    if errs:
        raise OutputContractError(
            f"标注行未通过官方 annotation_errors 安检: {errs}",
            error_code="ERR_ANNOTATION_CONTRACT",
            stage="annotate.cli_annotate",
            retryable=False,
            upstream_ref={"annotation_id": target_row["annotation_id"], "contract_errors": errs},
        )
    return row


def _resolve_material(task: dict[str, Any], material_id: str, page_index: int, input_dir: Path) -> dict[str, Any]:
    for m in task["materials"]:
        if m["material_id"] == material_id and m["page_index"] == page_index:
            if not contracts.safe_relative(m["relative_path"]):
                raise InputContractError(
                    f"不安全的素材相对路径: {m['relative_path']!r}",
                    error_code="ERR_INPUT_UNSAFE_PATH",
                    stage="annotate.cli_annotate",
                    upstream_ref={"material_id": material_id},
                )
            return {**m, "abs_path": str((input_dir / m["relative_path"]).resolve())}
    raise InputContractError(
        f"(material_id, page_index)=({material_id}, {page_index}) 不属于该任务",
        error_code="ERR_ANNOTATE_MATERIAL_NOT_IN_TASK",
        stage="annotate.cli_annotate",
        upstream_ref={"material_id": material_id},
    )


def _get_or_build_pool(
    pool_cache: dict[str, tuple[Any, dict[str, Any]]],
    unit_ctx: dict[str, Any],
    target: dict[str, Any],
    input_dir: Path,
) -> tuple[Any, dict[str, Any]]:
    key = f"{target['material_id']}#{target['page_index']}"
    cache_key = f"{unit_ctx['raw_task']['audit_unit_id']}:{key}"
    if cache_key in pool_cache:
        return pool_cache[cache_key]
    mat = _resolve_material(unit_ctx["raw_task"], target["material_id"], target["page_index"], input_dir)
    image = load_material_image(Path(mat["abs_path"]), mat["media_type"], mat["page_index"], mat["material_id"])
    # Reuse infer's VisualToolOutput when it covers all tools we need; otherwise run full toolbox once.
    vo = unit_ctx.get("visual_tool_outputs_by_material", {}).get(key)
    if not isinstance(vo, dict) or not vo.get("ocr_lines"):
        vo = run_visual_toolbox(mat, requested_tools=set(ANNOTATE_VISION_TOOLS))
    elif vo.get("matrix_grid") is None and not vo.get("occlusions"):
        vo = run_visual_toolbox(mat, requested_tools=set(ANNOTATE_VISION_TOOLS))
    pool = build_som_candidate_pool(image, vo, mat["material_id"], mat["page_index"])
    pool_cache[cache_key] = (image, pool)
    return image, pool


def run_annotate_cli(
    input_path: Path,
    targets_path: Path,
    artifacts_dir: Path,
    out_path: Path,
    *,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
    verify_hashes: bool = True,
    cache_dir: Path | None = None,
    infer_runner: Any | None = None,
) -> dict[str, Any]:
    in_path = Path(input_path).resolve()
    input_dir = in_path.parent
    out_file = Path(out_path).resolve()
    # Official naming (04_最小对接样例/app.py): str(out)+'.errors.json' / str(out)+'.trace.jsonl'
    errors_file = Path(str(out_file) + ".errors.json")
    trace_file = Path(str(out_file) + ".trace.jsonl")

    cfg_path = Path(artifacts_dir) / "engine" / "runtime_config.json"
    runtime_cfg: dict[str, Any] | None = None
    if cfg_path.is_file():
        try:
            runtime_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            runtime_cfg = None
    if vlm_client is None and use_deepseek:
        vlm_client = DeepSeekVisionClient(role="annotate", runtime_config=runtime_cfg)

    # M1: joint validation + infer reuse
    tasks_by_id, targets, errors = load_and_validate_targets(in_path, Path(targets_path))
    needed = {t["audit_unit_id"] for t in targets}
    unit_contexts, failed_units, _ = resolve_unit_infer_contexts(
        tasks_by_id,
        needed,
        input_dir,
        Path(artifacts_dir),
        vlm_client=vlm_client,
        binder_client=binder_client if binder_client is not None else (vlm_client if not use_deepseek else None),
        use_deepseek=use_deepseek,
        verify_hashes=verify_hashes,
        cache_dir=cache_dir,
        infer_runner=infer_runner,
    )

    rows: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    pool_cache: dict[str, tuple[Any, dict[str, Any]]] = {}

    for target in targets:
        aid, uid = target["annotation_id"], target["audit_unit_id"]
        t0 = time.monotonic()
        if uid in failed_units:
            env = failed_units[uid]
            errors.append(
                make_annotation_error_record(
                    aid, uid, env.get("error_class", "UpstreamInferError"),
                    env.get("error_code", "ERR_UPSTREAM_INFER_FAILED"), "annotate.context_loader",
                    "上游 infer 失败，无法给出全局 label（不伪造）", env,
                )
            )
            traces.append({"annotation_id": aid, "audit_unit_id": uid, "error_envelope": env})
            continue

        unit_ctx = unit_contexts[uid]
        last_exc: AuditRuntimeError | None = None
        for attempt in range(2):
            try:
                image, pool = _get_or_build_pool(pool_cache, unit_ctx, target, input_dir)  # M2
                draft = ground_target_with_som(target, pool, image, vlm_client)            # M3
                value = normalize_annotation_value(                                         # M4
                    draft["raw_value"], target, draft["visual_readability"], draft["target_kind"]
                )
                status = verify_target_status(
                    value, draft["visual_readability"], target, unit_ctx["compiled_rule"], resolve_capability
                )
                if status == "unreadable":
                    value = None
                row = validate_and_finalize_annotation(draft, value, status, target, unit_ctx)  # M5
                rows.append(row)
                traces.append(
                    {
                        "annotation_id": aid,
                        "audit_unit_id": uid,
                        "global_label_source": "infer",
                        "infer_trace_id": unit_ctx["infer_pred"].get("trace_id"),
                        "artifact_version": unit_ctx.get("artifact_version"),
                        "selected_cids": draft["selected_cids"],
                        "target_kind": draft["target_kind"],
                        "raw_value": draft["raw_value"],
                        "final_value": row["value"],
                        "status": status,
                        "vlm_trace": draft["vlm_trace"],
                        "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
                        "error_envelope": None,
                    }
                )
                last_exc = None
                break
            except AuditRuntimeError as exc:
                last_exc = exc
                if exc.retryable and attempt == 0:
                    continue
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = AuditRuntimeError(
                    f"未预期运行时异常: {exc}", error_code="ERR_UNEXPECTED_RUNTIME",
                    stage="annotate.cli_annotate", retryable=False,
                )
                break
        if last_exc is not None:
            env = last_exc.to_envelope()
            errors.append(
                make_annotation_error_record(
                    aid, uid, env["error_class"], env["error_code"], env["stage"], env["message"], env
                )
            )
            traces.append({"annotation_id": aid, "audit_unit_id": uid, "error_envelope": env})

    write_strict_jsonl(rows, out_file)
    write_strict_jsonl(traces, trace_file)
    errors_file.write_text(json.dumps(errors, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    return {
        "target_count": len(targets) + sum(1 for e in errors if e["error_code"] == "ERR_TARGET_CONTRACT_INVALID"),
        "annotated_count": len(rows),
        "error_count": len(errors),
        "out_path": str(out_file),
        "errors_path": str(errors_file),
        "trace_path": str(trace_file),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O2 AI Vigor Annotate CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("annotate", help="Fine-grained target annotation")
    p.add_argument("--input", required=True, type=Path)
    p.add_argument("--targets", required=True, type=Path)
    p.add_argument("--artifacts", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--skip-hash-verify", action="store_true")
    args = parser.parse_args(argv)
    try:
        summary = run_annotate_cli(
            args.input, args.targets, args.artifacts, args.out, verify_hashes=not args.skip_hash_verify
        )
    except (AuditRuntimeError, contracts.ContractError, FileNotFoundError, OSError, ValueError) as exc:
        print(f"[annotate ERROR] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
