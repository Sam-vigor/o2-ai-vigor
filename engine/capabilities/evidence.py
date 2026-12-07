"""Unified evidence object builder and validator (cap.evidence_builder@1.0.0).

Pure deterministic implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

import math
from typing import Any

from engine.capabilities.registry import register_capability


def _is_valid_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def validate_bbox(bbox: list[float] | None) -> tuple[bool, str | None]:
    """Validate optional normalized bbox [x1, y1, x2, y2].

    Rejects booleans, non-finite numbers, out-of-range values, empty or reversed boxes.
    """
    if bbox is None:
        return True, None
    if not isinstance(bbox, list) or len(bbox) != 4:
        return False, "bbox 必须是长度为 4 的列表 [x1, y1, x2, y2]"
    for idx, coord in enumerate(bbox):
        if not _is_valid_number(coord):
            return False, f"bbox 第 {idx} 个坐标必须为有限数值且不能是布尔值"
    x1, y1, x2, y2 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    if not (0.0 <= x1 < x2 <= 1.0):
        return False, f"bbox 水平坐标须满足 0 <= x1 < x2 <= 1，实际为 [{x1}, {x2}]"
    if not (0.0 <= y1 < y2 <= 1.0):
        return False, f"bbox 垂直坐标须满足 0 <= y1 < y2 <= 1，实际为 [{y1}, {y2}]"
    return True, None


@register_capability(
    cap_id="cap.evidence_builder",
    version="1.0.0",
    category="evidence",
    description="构造并校验统一证据对象（material_id、非布尔正整数 page_index、非空 fact、可选有序归一化 bbox）",
    input_schema={
        "material_id": "string",
        "page_index": "integer(>=1, non-bool)",
        "fact": "non-empty string",
        "bbox": "optional list[float] length 4 in [0,1]",
        "rule_quote": "optional string",
    },
    params_schema={
        "valid_materials": "optional dict[str, set[int]]",
    },
)
def build_evidence_item(
    material_id: str,
    page_index: int,
    fact: str,
    bbox: list[float] | None = None,
    rule_quote: str | None = None,
    valid_materials: dict[str, set[int]] | None = None,
) -> dict[str, Any]:
    """Build and strictly validate a single EvidenceItem dict."""
    if not isinstance(material_id, str) or not material_id.strip():
        raise ValueError("material_id 必须为非空字符串")
    if not isinstance(page_index, int) or isinstance(page_index, bool) or page_index < 1:
        raise ValueError("page_index 必须为非布尔正整数 (>= 1)")
    if not isinstance(fact, str) or not fact.strip():
        raise ValueError("fact 必须为非空字符串")

    mat_id = material_id.strip()
    fact_clean = fact.strip()

    if valid_materials is not None:
        if mat_id not in valid_materials:
            raise ValueError(f"material_id '{mat_id}' 不在当前审核单元的合法材料列表中")
        if page_index not in valid_materials[mat_id]:
            raise ValueError(
                f"page_index {page_index} 不在材料 '{mat_id}' 的合法页码集合 {sorted(valid_materials[mat_id])} 中"
            )

    ok, err = validate_bbox(bbox)
    if not ok:
        raise ValueError(err or "非法 bbox")

    item: dict[str, Any] = {
        "material_id": mat_id,
        "page_index": page_index,
        "fact": fact_clean,
    }
    if bbox is not None:
        item["bbox"] = [float(v) for v in bbox]
    if isinstance(rule_quote, str) and rule_quote.strip():
        item["rule_quote"] = rule_quote.strip()
    return item


def deduplicate_evidence(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order-preserving deduplication of EvidenceItem dicts."""
    seen: set[tuple[Any, ...]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        bbox = item.get("bbox")
        bbox_key = tuple(float(v) for v in bbox) if isinstance(bbox, list) else ()
        key = (
            item.get("material_id"),
            item.get("page_index"),
            item.get("fact"),
            bbox_key,
        )
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
