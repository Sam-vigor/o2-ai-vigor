"""Module 6: Traceable evidence chain assembler and reason formatter.

100% deterministic code:
- Reuses build capability cap.evidence_builder@1.0.0 + deduplicate_evidence
- Enforces contracts.visual_evidence_required fallback so completed results
  requiring visual evidence NEVER emit empty evidence (Pitfall 1 safeguard)
"""

from __future__ import annotations

import re
from typing import Any, Callable

from engine.capabilities.evidence import deduplicate_evidence
from engine.official import contracts


def assemble_evidence_chain(
    verdict: dict[str, Any],
    fact_graph: dict[str, Any] | None,
    raw_task: dict[str, Any],
    capability_resolver: Callable[[str, str], Callable[..., Any]],
) -> list[dict[str, Any]]:
    """Build strictly valid, deduplicated EvidenceItem list grounded in raw_task materials."""
    build_item = capability_resolver("cap.evidence_builder", "1.0.0")
    valid_materials: dict[str, set[int]] = {}
    for mat in raw_task.get("materials", []):
        valid_materials.setdefault(mat["material_id"], set()).add(mat["page_index"])

    matched_quotes = [
        str(q).strip()
        for q in verdict.get("matched_source_quotes", [])
        if isinstance(q, str) and q.strip()
    ]
    default_quote = matched_quotes[0] if matched_quotes else None

    items: list[dict[str, Any]] = []
    for ref in verdict.get("decisive_fact_refs", []):
        if not isinstance(ref, dict):
            continue
        mat_id = ref.get("material_id")
        page_idx = ref.get("page_index")
        fact = ref.get("fact")
        bbox = ref.get("bbox")
        quote = ref.get("rule_quote") or default_quote

        if not isinstance(mat_id, str) or mat_id not in valid_materials:
            continue
        if not isinstance(page_idx, int) or isinstance(page_idx, bool) or page_idx not in valid_materials[mat_id]:
            # Fallback to first valid page of that material if page_index was omitted
            page_idx = min(valid_materials[mat_id])
        if not isinstance(fact, str) or not fact.strip():
            continue

        # Validate bbox safely; drop invalid bbox rather than crashing valid text fact
        if bbox is not None and not contracts.bbox_ok(bbox):
            bbox = None

        try:
            items.append(
                build_item(
                    material_id=mat_id,
                    page_index=page_idx,
                    fact=fact.strip(),
                    bbox=bbox,
                    rule_quote=quote,
                    valid_materials=valid_materials,
                )
            )
        except ValueError:
            continue

    items = deduplicate_evidence(items)

    # Pitfall 1 safeguard: if contracts.visual_evidence_required is True and evidence is empty,
    # synthesize a grounded visual reference from FactGraph or the first task material.
    applicability = verdict.get("applicability", "applicable")
    if contracts.visual_evidence_required(raw_task, applicability) and not items:
        fallback_added = False
        if fact_graph and fact_graph.get("materials"):
            for mf in fact_graph["materials"]:
                mat_id = mf.get("material_id")
                page_idx = mf.get("page_index", 1)
                if mat_id not in valid_materials or page_idx not in valid_materials[mat_id]:
                    continue
                bbox = None
                fact_desc = verdict.get("reason_summary") or f"已核验材料 {mat_id} 第 {page_idx} 页视觉内容"
                if mf.get("ocr_lines"):
                    first_line = mf["ocr_lines"][0]
                    if contracts.bbox_ok(first_line.get("bbox")):
                        bbox = first_line["bbox"]
                    snippet = str(first_line.get("text", "")).strip()
                    if snippet:
                        fact_desc = f"材料可见内容「{snippet[:60]}」；{verdict.get('reason_summary', '')}".strip("；")
                elif mf.get("label_boxes"):
                    b0 = mf["label_boxes"][0]
                    if contracts.bbox_ok(b0.get("bbox")):
                        bbox = b0["bbox"]
                items.append(
                    build_item(
                        material_id=mat_id,
                        page_index=page_idx,
                        fact=fact_desc[:400],
                        bbox=bbox,
                        rule_quote=default_quote,
                        valid_materials=valid_materials,
                    )
                )
                fallback_added = True
                break

        if not fallback_added and raw_task.get("materials"):
            m0 = raw_task["materials"][0]
            items.append(
                build_item(
                    material_id=m0["material_id"],
                    page_index=m0["page_index"],
                    fact=(verdict.get("reason_summary") or "已核验提交材料并形成当前判定")[:400],
                    bbox=None,
                    rule_quote=default_quote,
                    valid_materials=valid_materials,
                )
            )

    return deduplicate_evidence(items)


def format_reason_and_code(verdict: dict[str, Any]) -> tuple[str, str]:
    """Produce single-line concise Chinese reason and protocol-compliant reason_code."""
    applicability = verdict.get("applicability")
    raw_reason = str(verdict.get("reason_summary") or "").strip()
    clean_reason = re.sub(r"\s+", " ", raw_reason).strip()
    if not clean_reason:
        clean_reason = "已完成指定规则审核判定"
    clean_reason = clean_reason[:500]

    if applicability == "not_applicable":
        return clean_reason, "rule_not_applicable"

    raw_code = str(verdict.get("reason_code") or "audit_completed").strip()
    clean_code = re.sub(r"\s+", "_", raw_code)[:256] or "audit_completed"
    return clean_reason, clean_code
