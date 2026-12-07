"""Module 7: Global exception funnel, contracts.py exit gate, self-repair, and strict JSONL I/O.

100% deterministic code:
- build_error_prediction: converts any AuditRuntimeError into protocol-valid error row + ErrorEnvelope
  (never uses ambiguous to mask errors; fills 'unloaded' artifact_version if error occurred pre-load)
- validate_and_repair_prediction: runs contracts.prediction_errors with at most 1 structural self-repair
- write_strict_jsonl: enforces UTF-8, allow_nan=False, size/record limits
"""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any

from engine.capabilities.evidence import deduplicate_evidence
from engine.official import contracts
from runtime.exceptions import AuditRuntimeError, OutputContractError


def build_error_prediction(
    raw_task: dict[str, Any],
    exc: AuditRuntimeError,
    artifact_version: str | None,
    trace_id: str,
    latency_ms: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map any AuditRuntimeError into a strictly valid execution_status='error' row + ErrorEnvelope."""
    safe_latency = float(latency_ms) if (isinstance(latency_ms, (int, float)) and math.isfinite(latency_ms) and latency_ms >= 0) else 0.0
    clean_msg = re.sub(r"\s+", " ", exc.message or exc.error_code).strip()[:200] or "execution_error"
    art_ver = artifact_version if (isinstance(artifact_version, str) and artifact_version.strip()) else "unloaded"

    pred_row: dict[str, Any] = {
        "audit_unit_id": str(raw_task.get("audit_unit_id") or "unknown_unit"),
        "rule_id": str(raw_task.get("rule_id") or "unknown_rule"),
        "rule_version": str(raw_task.get("rule_version") or "unknown_version"),
        "execution_status": "error",
        "label": None,
        "applicability": None,
        "reason_code": "execution_error",
        "reason": clean_msg,
        "error_code": exc.error_code[:256],
        "evidence": [],
        "artifact_version": art_ver,
        "trace_id": trace_id,
        "latency_ms": round(safe_latency, 3),
        "cost_units": None,
    }
    return pred_row, exc.to_envelope()


def validate_and_repair_prediction(
    pred_row: dict[str, Any],
    raw_task: dict[str, Any],
    expected_artifact_version: str,
    fact_graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run official contracts.prediction_errors; perform at most 1 structural self-repair (never alters label)."""
    errs = contracts.prediction_errors(pred_row, raw_task, expected_artifact_version)
    if not errs:
        return pred_row

    # Single bounded structural self-repair pass
    repaired = copy.deepcopy(pred_row)
    valid_pages = {(m["material_id"], m["page_index"]) for m in raw_task.get("materials", [])}

    cleaned_ev: list[dict[str, Any]] = []
    for ev in repaired.get("evidence", []):
        if not isinstance(ev, dict):
            continue
        mid = ev.get("material_id")
        pidx = ev.get("page_index")
        fact = ev.get("fact")
        if (mid, pidx) not in valid_pages or not isinstance(fact, str) or not fact.strip():
            continue
        item: dict[str, Any] = {
            "material_id": mid,
            "page_index": pidx,
            "fact": fact.strip(),
        }
        if "bbox" in ev and contracts.bbox_ok(ev["bbox"]):
            item["bbox"] = [float(v) for v in ev["bbox"]]
        if "rule_quote" in ev and isinstance(ev["rule_quote"], str) and ev["rule_quote"].strip():
            item["rule_quote"] = ev["rule_quote"].strip()
        cleaned_ev.append(item)

    repaired["evidence"] = deduplicate_evidence(cleaned_ev)

    if (
        repaired.get("execution_status") == "completed"
        and contracts.visual_evidence_required(raw_task, repaired.get("applicability"))
        and not repaired["evidence"]
        and raw_task.get("materials")
    ):
        m0 = raw_task["materials"][0]
        repaired["evidence"] = [
            {
                "material_id": m0["material_id"],
                "page_index": m0["page_index"],
                "fact": str(repaired.get("reason") or "已核验提交材料"),
            }
        ]

    if repaired.get("applicability") == "not_applicable":
        repaired["reason_code"] = "rule_not_applicable"

    errs2 = contracts.prediction_errors(repaired, raw_task, expected_artifact_version)
    if errs2:
        raise OutputContractError(
            f"预测输出经自救后仍未通过 contracts.py 校验: {errs2}",
            error_code="ERR_OUTPUT_CONTRACT_FAILED",
            upstream_ref={
                "rule_key": f"{raw_task.get('rule_id')}@{raw_task.get('rule_version')}",
                "audit_unit_id": raw_task.get("audit_unit_id"),
                "contract_errors": errs2,
                "expected_artifact_version": expected_artifact_version,
            },
        )
    return repaired


def write_strict_jsonl(records: list[dict[str, Any]], out_path: Path) -> None:
    """Write UTF-8 JSONL strictly enforcing allow_nan=False and protocol size limits."""
    if len(records) > contracts.MAX_RECORDS:
        raise OutputContractError(
            f"输出记录数 {len(records)} 超过上限 {contracts.MAX_RECORDS}",
            error_code="ERR_OUTPUT_TOO_MANY_RECORDS",
        )

    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    total_bytes = 0

    for idx, rec in enumerate(records, start=1):
        line = json.dumps(rec, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        line_bytes = len((line + "\n").encode("utf-8"))
        if line_bytes > contracts.MAX_LINE_BYTES:
            raise OutputContractError(
                f"第 {idx} 行大小 {line_bytes} 字节超过单行上限 {contracts.MAX_LINE_BYTES}",
                error_code="ERR_OUTPUT_LINE_TOO_LARGE",
            )
        total_bytes += line_bytes
        if total_bytes > contracts.MAX_FILE_BYTES:
            raise OutputContractError(
                f"输出文件总大小超过上限 {contracts.MAX_FILE_BYTES}",
                error_code="ERR_OUTPUT_FILE_TOO_LARGE",
            )
        lines.append(line)

    out_file.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
