"""Deterministic consistency check for incomplete component tables, not page-wide occlusion."""
from __future__ import annotations

from typing import Any
import unicodedata


def occluded_pair_table_evidence(
    fact_graph: dict[str, Any], sources: dict[str, Any], evidence: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    def ids(raw: Any) -> set[str]:
        def norm(value: Any) -> str:
            return unicodedata.normalize('NFKC', str(value)).strip()
        if isinstance(raw, dict):
            return {norm(k) for k in raw}
        if isinstance(raw, list):
            return {norm(r['component_id']) for r in raw if isinstance(r, dict)
                    and r.get('component_id') is not None and r.get('is_voided') is not True}
        return set()

    # A readable supplement which completes the table must not be overridden.
    if not (ids(sources.get('declared_pairs')) - ids(sources.get('actual_pairs'))):
        return []

    def overlap(a: Any, b: Any) -> bool:
        if not isinstance(a, (list, tuple)) or not isinstance(b, (list, tuple)) or len(a) != 4 or len(b) != 4:
            return False
        try:
            return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])
        except TypeError:
            return False

    found = []
    for material in fact_graph.get('materials', []):
        if material.get('is_voided') in (True, 'voided'):
            continue
        refs = [e for e in evidence if e.get('material_id') == material.get('material_id')
                and e.get('page_index') == material.get('page_index')]
        if not refs:
            continue
        for box in material.get('label_boxes', []):
            if box.get('is_voided') in (True, 'voided'):
                continue
            # Only the table/label containing the actual pairing evidence is relevant.
            if not any(overlap(box.get('bbox'), e.get('bbox')) for e in refs):
                continue
            for occ in material.get('occlusions', []):
                if overlap(box.get('bbox'), occ.get('bbox')):
                    found.append({
                        'material_id': material['material_id'], 'page_index': material['page_index'],
                        'bbox': occ['bbox'],
                        'fact': '已读取组件配对所在的表格区域存在遮挡，当前记录不能证明未读组件明确缺失',
                    })
    return found
