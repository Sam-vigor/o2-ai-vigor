"""Carrier threshold and 2D spatial visual geometry capabilities.

Provides cap.carrier_threshold@1.0.0 and cap.spatial_visual@1.0.0.
Pure deterministic implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from engine.capabilities.evidence import validate_bbox
from engine.capabilities.registry import make_outcome, register_capability


def _to_dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


@register_capability(
    cap_id="cap.carrier_threshold",
    version="1.0.0",
    category="carrier",
    description="按申报包装尺寸与显式阈值参数裁决标签载体（外包装 vs 附签及连接关系）",
    input_schema={
        "size_mm": "number | null",
        "on_outer_package": "bool",
        "on_attached_tag": "bool",
        "tag_connected": "bool | null",
    },
    params_schema={
        "threshold_mm": "number (e.g. 100 or 80)",
    },
)
def check_carrier_threshold(
    size_mm: float | int | Decimal | None,
    threshold_mm: float | int | Decimal,
    on_outer_package: bool,
    on_attached_tag: bool,
    tag_connected: bool | None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate outer package vs attached tag carrier rule against explicit threshold_mm."""
    cap_ref = "cap.carrier_threshold@1.0.0"

    size_dec = _to_dec(size_mm)
    thresh_dec = _to_dec(threshold_mm)
    if thresh_dec is None or thresh_dec <= Decimal("0"):
        raise ValueError(f"threshold_mm 必须为正数，实际为 {threshold_mm!r}")

    if size_dec is None:
        return make_outcome(
            status="ambiguous",
            reason_code="package_size_unknown",
            reason="包装尺寸申报值缺失或不可用，无法判断适用外包装还是附签载体",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if size_dec >= thresh_dec:
        if on_outer_package:
            return make_outcome(
                status="pass",
                reason_code="carrier_outer_package_ok",
                reason=f"包装尺寸 {size_dec}mm >= {thresh_dec}mm，标签位于外包装，满足要求",
                capability_ref=cap_ref,
                evidence=evidence,
            )
        return make_outcome(
            status="reject",
            reason_code="carrier_must_be_outer_package",
            reason=f"包装尺寸 {size_dec}mm >= {thresh_dec}mm，须印制或粘贴在外包装上，不可仅使用附签",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    # size_dec < thresh_dec
    if on_outer_package:
        return make_outcome(
            status="pass",
            reason_code="carrier_small_outer_package_ok",
            reason=f"包装尺寸 {size_dec}mm < {thresh_dec}mm，标签位于外包装，满足要求",
            capability_ref=cap_ref,
            evidence=evidence,
        )
    if on_attached_tag:
        if tag_connected is True:
            return make_outcome(
                status="pass",
                reason_code="carrier_attached_tag_connected_ok",
                reason=f"包装尺寸 {size_dec}mm < {thresh_dec}mm，使用附签且连接关系明确，满足要求",
                capability_ref=cap_ref,
                evidence=evidence,
            )
        if tag_connected is False:
            return make_outcome(
                status="reject",
                reason_code="carrier_tag_disconnected",
                reason=f"包装尺寸 {size_dec}mm < {thresh_dec}mm，但仅见脱离载体的附签，未体现连接关系",
                capability_ref=cap_ref,
                evidence=evidence,
            )
        return make_outcome(
            status="ambiguous",
            reason_code="carrier_tag_connection_uncertain",
            reason=f"包装尺寸 {size_dec}mm < {thresh_dec}mm，附签与包装的连接关系不明确",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    return make_outcome(
        status="reject",
        reason_code="carrier_field_missing",
        reason="外包装和附签上均未见有效目标标签",
        capability_ref=cap_ref,
        evidence=evidence,
    )


def _segment_intersects_aabb(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> bool:
    """Liang-Barsky 2D line segment vs axis-aligned bounding box intersection test."""
    dx = x2 - x1
    dy = y2 - y1
    t0 = 0.0
    t1 = 1.0
    for p, q in (
        (-dx, x1 - bx1),
        (dx, bx2 - x1),
        (-dy, y1 - by1),
        (dy, by2 - y1),
    ):
        if p == 0.0:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


@register_capability(
    cap_id="cap.spatial_visual",
    version="1.0.0",
    category="spatial",
    description="基于结构化视觉坐标与属性的确定性几何裁决（upper_half / left_of / min_height_ratio / no_cut_line_cross / icon_count_exact / same_label_box）",
    input_schema={"visual_facts": "dict"},
    params_schema={
        "mode": "string",
        "params": "optional dict",
    },
)
def check_spatial_geometry(
    visual_facts: dict[str, Any],
    mode: str,
    params: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministic geometric judgment over extracted visual coordinates and attributes."""
    cap_ref = "cap.spatial_visual@1.0.0"
    cfg = params or {}

    if mode == "upper_half":
        bbox = visual_facts.get("bbox")
        ok, err = validate_bbox(bbox)
        if not ok or bbox is None:
            return make_outcome("ambiguous", "spatial_bbox_missing", err or "目标位置框缺失", cap_ref, evidence)
        cy = (float(bbox[1]) + float(bbox[3])) / 2.0
        if cy <= 0.5:
            return make_outcome("pass", "spatial_upper_half_ok", f"目标中心点纵坐标 cy={cy:.4f} <= 0.5，位于上半区", cap_ref, evidence)
        return make_outcome("reject", "spatial_not_upper_half", f"目标中心点纵坐标 cy={cy:.4f} > 0.5，不在上半区", cap_ref, evidence)

    if mode == "left_of":
        bbox_a = visual_facts.get("bbox_a")
        bbox_b = visual_facts.get("bbox_b")
        ok_a, _ = validate_bbox(bbox_a)
        ok_b, _ = validate_bbox(bbox_b)
        if not ok_a or not ok_b or bbox_a is None or bbox_b is None:
            return make_outcome("ambiguous", "spatial_pair_bbox_missing", "左右相对位置比对的目标框缺失或非法", cap_ref, evidence)
        cx_a = (float(bbox_a[0]) + float(bbox_a[2])) / 2.0
        cx_b = (float(bbox_b[0]) + float(bbox_b[2])) / 2.0
        if cx_a < cx_b:
            return make_outcome("pass", "spatial_left_of_ok", f"目标 A 中心 cx={cx_a:.4f} 位于目标 B 中心 cx={cx_b:.4f} 左侧", cap_ref, evidence)
        return make_outcome("reject", "spatial_not_left_of", f"目标 A 中心 cx={cx_a:.4f} 不在目标 B 中心 cx={cx_b:.4f} 左侧", cap_ref, evidence)

    if mode == "min_height_ratio":
        mark_bbox = visual_facts.get("mark_bbox")
        text_bbox = visual_facts.get("text_bbox")
        ratio = _to_dec(cfg.get("ratio"))
        ok_m, _ = validate_bbox(mark_bbox)
        ok_t, _ = validate_bbox(text_bbox)
        if not ok_m or not ok_t or mark_bbox is None or text_bbox is None or ratio is None:
            return make_outcome("ambiguous", "spatial_height_input_missing", "高度比例比对的目标框或比例阈值缺失", cap_ref, evidence)
        h_mark = Decimal(str(mark_bbox[3])) - Decimal(str(mark_bbox[1]))
        h_text = Decimal(str(text_bbox[3])) - Decimal(str(text_bbox[1]))
        if h_mark >= ratio * h_text:
            return make_outcome("pass", "spatial_height_ratio_ok", f"标记高度 {h_mark} >= {ratio} * 文字高度 {h_text}", cap_ref, evidence)
        return make_outcome("reject", "spatial_height_ratio_failed", f"标记高度 {h_mark} < {ratio} * 文字高度 {h_text}", cap_ref, evidence)

    if mode == "no_cut_line_cross":
        cut_line = visual_facts.get("cut_line")
        field_bbox = visual_facts.get("field_bbox")
        ok_f, _ = validate_bbox(field_bbox)
        if not ok_f or field_bbox is None:
            return make_outcome("ambiguous", "spatial_field_bbox_missing", "待检查字段区域框缺失", cap_ref, evidence)
        if cut_line is None:
            return make_outcome("pass", "spatial_no_cut_line", "未见开封切线穿过字段区域", cap_ref, evidence)
        if not isinstance(cut_line, list) or len(cut_line) != 4:
            return make_outcome("ambiguous", "spatial_cut_line_invalid", "切线坐标格式非法", cap_ref, evidence)
        x1, y1, x2, y2 = [float(v) for v in cut_line]
        bx1, by1, bx2, by2 = [float(v) for v in field_bbox]
        if _segment_intersects_aabb(x1, y1, x2, y2, bx1, by1, bx2, by2):
            return make_outcome("reject", "spatial_cut_line_crosses_field", "开封切线穿过目标字段区域", cap_ref, evidence)
        return make_outcome("pass", "spatial_cut_line_clear", "开封切线未穿过目标字段区域", cap_ref, evidence)

    if mode == "icon_count_exact":
        count = visual_facts.get("count")
        expected = cfg.get("expected_count")
        if count is None or isinstance(count, bool) or not isinstance(count, int):
            return make_outcome("ambiguous", "spatial_icon_count_unknown", "目标图标数量无法确认", cap_ref, evidence)
        if expected is None or isinstance(expected, bool) or not isinstance(expected, int):
            raise ValueError("icon_count_exact 必须提供整数 expected_count")
        if count == expected:
            return make_outcome("pass", "spatial_icon_count_ok", f"可见图标数量为 {count}，符合期望 {expected}", cap_ref, evidence)
        return make_outcome("reject", "spatial_icon_count_mismatch", f"可见图标数量为 {count}，不符合期望 {expected}", cap_ref, evidence)

    if mode == "same_label_box":
        box_ids = visual_facts.get("label_box_ids")
        field_present = visual_facts.get("field_present")
        if isinstance(field_present, list) and any(p is False for p in field_present):
            return make_outcome("reject", "spatial_required_field_missing", "完整清晰检查范围内缺少同一标签所需必填字段", cap_ref, evidence)
        if not isinstance(box_ids, list) or len(box_ids) < 2:
            return make_outcome("ambiguous", "spatial_label_boxes_insufficient", "缺少足够字段的标签边框归属信息", cap_ref, evidence)
        if any(isinstance(b, str) and b.strip().upper() in ("MISSING", "ABSENT") for b in box_ids):
            return make_outcome("reject", "spatial_required_field_missing", "完整清晰检查范围内缺少同一标签所需必填字段", cap_ref, evidence)
        if any(b is None or (isinstance(b, str) and not b.strip()) for b in box_ids):
            return make_outcome("ambiguous", "spatial_label_box_unknown", "部分字段所属标签边框无法确认", cap_ref, evidence)
        if len(set(box_ids)) == 1:
            return make_outcome("pass", "spatial_same_label_box_ok", f"所有目标字段均位于同一标签边框 ({box_ids[0]}) 内", cap_ref, evidence)
        return make_outcome("reject", "spatial_different_label_boxes", f"目标字段分散在不同标签边框内: {box_ids}", cap_ref, evidence)

    raise ValueError(f"Unsupported spatial geometry mode: {mode!r}")
