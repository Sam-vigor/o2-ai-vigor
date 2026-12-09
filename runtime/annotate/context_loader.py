"""Module 1: Joint task/target validation, deduplicated infer reuse, and upstream error interception.

Pure deterministic Python with zero rule_id hardcoding.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from engine.official import contracts
from runtime.cache import VersionedCache
from runtime.cli_infer import _process_one_task
from runtime.cross_verifier import DeepSeekVisionClient
from runtime.exceptions import InputContractError
from runtime.loader import load_and_verify_build_dir

TARGET_REQUIRED_KEYS = {
    "annotation_id",
    "audit_unit_id",
    "material_id",
    "page_index",
    "target",
    "value_type",
    "normalization",
    "bbox_format",
}


def make_annotation_error_record(
    annotation_id: Any,
    audit_unit_id: Any,
    error_class: str,
    error_code: str,
    stage: str,
    message: str,
    upstream_error_envelope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a standardized AnnotationErrorRecord for `<out>.errors.json`."""
    return {
        "annotation_id": annotation_id,
        "audit_unit_id": audit_unit_id,
        "error_class": error_class,
        "error_code": error_code,
        "stage": stage,
        "message": message,
        "upstream_error_envelope": upstream_error_envelope,
    }


def _validate_single_target(
    row: Any,
    seen_ids: set[str],
    tasks_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """Validate one target row against annotation_task.schema.json and INPUT_JSONL."""
    if not isinstance(row, dict):
        return ["target_not_object"]
    if set(row.keys()) != TARGET_REQUIRED_KEYS:
        return ["target_fields_mismatch"]

    errs: list[str] = []
    for k in ("annotation_id", "audit_unit_id", "material_id", "target"):
        if not contracts.nonempty(row.get(k), 4096):
            errs.append(f"invalid_{k}")
    if row.get("value_type") != "string_or_null":
        errs.append("invalid_value_type")
    if row.get("normalization") != "unicode_nfkc_strip":
        errs.append("invalid_normalization")
    if row.get("bbox_format") != "normalized_xyxy":
        errs.append("invalid_bbox_format")
    if not contracts.integer(row.get("page_index")):
        errs.append("invalid_page_index")

    aid = row.get("annotation_id")
    if isinstance(aid, str) and aid in seen_ids:
        errs.append("duplicate_annotation_id")

    uid = row.get("audit_unit_id")
    if isinstance(uid, str):
        task = tasks_by_id.get(uid)
        if task is None:
            errs.append("audit_unit_id_not_in_inputs")
        elif not errs:
            valid_pages = {(m["material_id"], m["page_index"]) for m in task.get("materials", [])}
            if (row["material_id"], row["page_index"]) not in valid_pages:
                errs.append("material_page_not_in_task")

    return errs


def load_and_validate_targets(
    tasks_path: Path,
    targets_path: Path,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Load INPUT_JSONL and TARGETS_JSONL strictly, isolating malformed targets without blocking valid ones.

    Returns:
      - tasks_by_id: valid task rows indexed by audit_unit_id
      - valid_targets: validated target rows in input order
      - init_errors: list of AnnotationErrorRecord for invalid/duplicate targets
    """
    try:
        raw_tasks = contracts.read_rows(Path(tasks_path), missing_ok=False)
    except contracts.ContractError as exc:
        raise InputContractError(
            f"INPUT_JSONL 读取或解析失败: {exc}",
            error_code="ERR_ANNOTATE_INPUT_READ_FAILED",
            stage="annotate.context_loader",
        ) from exc

    try:
        raw_targets = contracts.read_rows(Path(targets_path), missing_ok=False)
    except contracts.ContractError as exc:
        raise InputContractError(
            f"TARGETS_JSONL 读取或解析失败: {exc}",
            error_code="ERR_ANNOTATE_TARGETS_READ_FAILED",
            stage="annotate.context_loader",
        ) from exc

    tasks_by_id: dict[str, dict[str, Any]] = {}
    for task in raw_tasks:
        if isinstance(task, dict) and not contracts.input_errors(task):
            tasks_by_id[task["audit_unit_id"]] = task

    valid_targets: list[dict[str, Any]] = []
    init_errors: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, row in enumerate(raw_targets):
        errs = _validate_single_target(row, seen_ids, tasks_by_id)
        if errs:
            aid = row.get("annotation_id") if isinstance(row, dict) else f"row_{idx}"
            uid = row.get("audit_unit_id") if isinstance(row, dict) else None
            init_errors.append(
                make_annotation_error_record(
                    annotation_id=aid,
                    audit_unit_id=uid,
                    error_class="InputContractError",
                    error_code="ERR_TARGET_CONTRACT_INVALID",
                    stage="annotate.context_loader",
                    message=f"目标行校验失败: {', '.join(errs)}",
                    upstream_error_envelope=None,
                )
            )
            continue
        seen_ids.add(row["annotation_id"])
        valid_targets.append(row)

    return tasks_by_id, valid_targets, init_errors


def resolve_unit_infer_contexts(
    tasks_by_id: dict[str, dict[str, Any]],
    needed_unit_ids: set[str],
    input_dir: Path,
    build_dir: Path,
    *,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
    verify_hashes: bool = True,
    cache_dir: Path | None = None,
    infer_runner: Callable[..., tuple[dict[str, Any], dict[str, Any]]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """Run deduplicated `infer` per needed audit_unit_id and intercept upstream infer failures.

    Returns:
      - unit_contexts: dict[audit_unit_id, AnnotationUnitContext (Tray 1)]
      - failed_units: dict[audit_unit_id, ErrorEnvelope] for any unit where infer returned error
      - runtime_bundle: verified build_dir runtime bundle
    """
    runtime_bundle = load_and_verify_build_dir(Path(build_dir), verify_hashes=verify_hashes)
    cache = VersionedCache(cache_dir=cache_dir)

    runtime_cfg = runtime_bundle.get("runtime_config") if isinstance(runtime_bundle.get("runtime_config"), dict) else None
    if use_deepseek and infer_runner is None:
        if vlm_client is None:
            vlm_client = DeepSeekVisionClient(role="vlm", runtime_config=runtime_cfg)
        if binder_client is None:
            binder_client = DeepSeekVisionClient(role="binder", runtime_config=runtime_cfg)

    runner = infer_runner or _process_one_task
    unit_contexts: dict[str, dict[str, Any]] = {}
    failed_units: dict[str, dict[str, Any]] = {}
    rules_by_key = runtime_bundle.get("rules_by_key", {})
    manifest_by_key = runtime_bundle.get("manifest_by_key", {})

    for uid in sorted(needed_unit_ids):
        raw_task = tasks_by_id.get(uid)
        if raw_task is None:
            failed_units[uid] = {
                "error_class": "InputContractError",
                "error_code": "ERR_UNIT_NOT_FOUND",
                "stage": "annotate.context_loader",
                "retryable": False,
                "message": f"未在 INPUT_JSONL 中找到 audit_unit_id={uid}",
                "upstream_ref": {"audit_unit_id": uid},
            }
            continue

        pred_row, trace_rec = runner(
            raw_task,
            Path(input_dir),
            runtime_bundle,
            cache,
            vlm_client,
            binder_client,
        )

        if (
            isinstance(pred_row, dict)
            and pred_row.get("execution_status") == "completed"
            and pred_row.get("label") in contracts.LABELS
        ):
            vo_map: dict[str, dict[str, Any]] = {}
            for vo in trace_rec.get("visual_outputs") or []:
                if isinstance(vo, dict) and "material_id" in vo and "page_index" in vo:
                    vo_map[f"{vo['material_id']}#{vo['page_index']}"] = vo

            key = (raw_task["rule_id"], raw_task["rule_version"])
            art_ver = pred_row.get("artifact_version") or manifest_by_key.get(key, {}).get("artifact_version")
            unit_contexts[uid] = {
                "audit_unit_id": uid,
                "raw_task": raw_task,
                "global_label": pred_row["label"],
                "infer_pred": pred_row,
                "visual_tool_outputs_by_material": vo_map,
                "compiled_rule": rules_by_key.get(key, {}),
                "artifact_version": art_ver,
            }
        else:
            envelope = trace_rec.get("error_envelope") if isinstance(trace_rec, dict) else None
            if not isinstance(envelope, dict):
                envelope = {
                    "error_class": "UpstreamInferError",
                    "error_code": (pred_row or {}).get("error_code", "ERR_UPSTREAM_INFER_FAILED"),
                    "stage": "infer",
                    "retryable": False,
                    "message": (pred_row or {}).get("reason", "上游 infer 未返回有效完成结论"),
                    "upstream_ref": {"audit_unit_id": uid},
                }
            failed_units[uid] = envelope

    return unit_contexts, failed_units, runtime_bundle
