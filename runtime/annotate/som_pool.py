"""Module 2: Universal Set-of-Mark (SoM) high-precision candidate pool builder.

Pure deterministic OpenCV/NumPy/Pillow implementation with zero rule_id hardcoding.
Covers:
  - OCR text lines (`text_line`)
  - Solid-gray & diagonal-hatched occlusion blocks (`occlusion`)
  - Same-line text + occlusion horizontal merged boxes (`merged_occluded_line`)
  - Component matrix intersection cells (`matrix_cell`)
  - Geometric shapes & label boxes (`geometry_shape`, `label_box`)
  - Foreground-edge snapping fallback (`snap_bbox_to_foreground`)
"""

from __future__ import annotations

import io
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from engine.official import contracts


def _clamp_bbox(bbox: list[float]) -> list[float]:
    x1 = max(0.0, min(1.0, float(bbox[0])))
    y1 = max(0.0, min(1.0, float(bbox[1])))
    x2 = max(0.0, min(1.0, float(bbox[2])))
    y2 = max(0.0, min(1.0, float(bbox[3])))
    if x2 <= x1:
        x2 = min(1.0, x1 + 1e-4)
        if x2 <= x1:
            x1 = max(0.0, x2 - 1e-4)
    if y2 <= y1:
        y2 = min(1.0, y1 + 1e-4)
        if y2 <= y1:
            y1 = max(0.0, y2 - 1e-4)
    return [round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6)]


def detect_solid_gray_occlusions(
    image: np.ndarray,
    label_boxes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Detect uniform solid-gray rectangular occlusion patches distinct from page/label backgrounds."""
    del label_boxes  # Reserved for optional future scoping; full-page contrast check is already exact.
    h, w = image.shape[:2]
    if h < 16 or w < 16:
        return []

    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV)

    # Solid gray occlusion blocks: mid-gray intensity (70..208), low saturation (<38)
    mask = ((gray >= 70) & (gray <= 208) & (hsv[:, :, 1] < 38)).astype(np.uint8) * 255

    # Morphological opening strips thin lines, borders, and text strokes while keeping solid blocks
    open_k = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
    opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_k)

    contours, _ = cv2.findContours(opened, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    occlusions: list[dict[str, Any]] = []
    min_area = max(350.0, 0.0005 * float(h * w))

    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bw < 20 or bh < 14 or bw * bh < min_area:
            continue
        if bw > 0.70 * w or bh > 0.35 * h:
            continue
        # Exclude outer top header / bottom footer bars
        if y / float(h) < 0.12 or (y + bh) / float(h) > 0.90:
            continue
        aspect = max(bw / float(bh), bh / float(bw))
        if aspect > 16.0:
            continue

        area = cv2.contourArea(cnt)
        fill_ratio = area / float(max(1, bw * bh))
        if fill_ratio < 0.84:
            continue

        # Interior pixel uniformity: solid patch has very low intensity std
        pad_x = min(4, max(1, bw // 8))
        pad_y = min(4, max(1, bh // 8))
        interior = gray[y + pad_y : y + bh - pad_y, x + pad_x : x + bw - pad_x]
        if interior.size == 0 or float(np.std(interior)) > 14.0:
            continue
        interior_mean = float(np.mean(interior))

        # Verify sharp contrast against immediate 6px outer ring
        ring_pad = 6
        rx1, ry1 = max(0, x - ring_pad), max(0, y - ring_pad)
        rx2, ry2 = min(w, x + bw + ring_pad), min(h, y + bh + ring_pad)
        ring_mask = np.ones((ry2 - ry1, rx2 - rx1), dtype=bool)
        ring_mask[y - ry1 : y + bh - ry1, x - rx1 : x + bw - rx1] = False
        ring_pixels = gray[ry1:ry2, rx1:rx2][ring_mask]
        if ring_pixels.size == 0:
            continue
        if abs(float(np.median(ring_pixels)) - interior_mean) < 22.0:
            continue

        bbox = _clamp_bbox([x / float(w), y / float(h), (x + bw) / float(w), (y + bh) / float(h)])
        occlusions.append(
            {
                "occ_id": f"solid_occ_{len(occlusions)}",
                "bbox": bbox,
                "pattern": "solid_gray",
            }
        )

    occlusions.sort(key=lambda o: (round(o["bbox"][1], 3), round(o["bbox"][0], 3)))
    for idx, o in enumerate(occlusions):
        o["occ_id"] = f"solid_occ_{idx}"
    return occlusions


def _dedup_occlusions(
    existing: list[dict[str, Any]],
    solid: list[dict[str, Any]],
    iou_thresh: float = 0.5,
) -> list[dict[str, Any]]:
    """Combine diagonal-stripe and solid-gray occlusions without duplicates."""
    merged: list[dict[str, Any]] = []
    for item in list(existing) + list(solid):
        bbox = item.get("bbox")
        if not contracts.bbox_ok(bbox):
            continue
        if any(contracts.iou(bbox, prev["bbox"]) >= iou_thresh for prev in merged):
            continue
        merged.append(dict(item))
    merged.sort(key=lambda o: (round(o["bbox"][1], 3), round(o["bbox"][0], 3)))
    return merged


def merge_same_line_text_and_occlusion(
    ocr_lines: list[dict[str, Any]],
    occlusions: list[dict[str, Any]],
    y_overlap_min: float = 0.45,
    max_x_gap: float = 0.08,
) -> list[dict[str, Any]]:
    """Horizontally merge OCR field-prefix/text lines with adjacent same-row occlusion blocks."""
    merged_candidates: list[dict[str, Any]] = []
    seen_boxes: list[list[float]] = []

    for occ in occlusions:
        ob = occ.get("bbox")
        if not contracts.bbox_ok(ob):
            continue
        ox1, oy1, ox2, oy2 = ob
        oh = oy2 - oy1

        adjacent_lines: list[dict[str, Any]] = []
        for line in ocr_lines:
            lb = line.get("bbox")
            if not contracts.bbox_ok(lb):
                continue
            lx1, ly1, lx2, ly2 = lb
            lh = ly2 - ly1
            inter_y = max(0.0, min(oy2, ly2) - max(oy1, ly1))
            if inter_y / max(1e-6, min(oh, lh)) < y_overlap_min:
                continue

            # Horizontal adjacency or slight overlap
            gap_right = ox1 - lx2  # occlusion to the right of text
            gap_left = lx1 - ox2   # text to the right of occlusion
            horiz_overlap = min(ox2, lx2) > max(ox1, lx1)
            if horiz_overlap or (0.0 <= gap_right <= max_x_gap) or (0.0 <= gap_left <= max_x_gap):
                adjacent_lines.append(line)

        if not adjacent_lines:
            continue

        adjacent_lines.sort(key=lambda l: l["bbox"][0])
        all_boxes = [ob] + [l["bbox"] for l in adjacent_lines]
        mb = _clamp_bbox(
            [
                min(b[0] for b in all_boxes),
                min(b[1] for b in all_boxes),
                max(b[2] for b in all_boxes),
                max(b[3] for b in all_boxes),
            ]
        )
        if any(contracts.iou(mb, prev) >= 0.92 for prev in seen_boxes):
            continue
        seen_boxes.append(mb)

        left_texts = [l["text"] for l in adjacent_lines if l["bbox"][0] <= ox1]
        right_texts = [l["text"] for l in adjacent_lines if l["bbox"][0] > ox1]
        parts = left_texts + ["[OCCLUDED]"] + right_texts
        merged_candidates.append(
            {
                "kind": "merged_occluded_line",
                "bbox": mb,
                "ocr_text": " ".join(p for p in parts if p).strip(),
                "meta": {
                    "merged_line_ids": [l.get("line_id") for l in adjacent_lines],
                    "merged_occ_id": occ.get("occ_id"),
                    "pattern": occ.get("pattern", "unknown"),
                },
            }
        )

    return merged_candidates


def extract_matrix_cell_candidates(matrix_grid: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Convert parsed component correspondence matrix cells into SoM candidates."""
    if not isinstance(matrix_grid, dict):
        return []
    out: list[dict[str, Any]] = []
    for cell in matrix_grid.get("cells") or []:
        bbox = cell.get("bbox")
        if not contracts.bbox_ok(bbox):
            continue
        row_label = str(cell.get("row_label", ""))
        col_label = str(cell.get("col_label", ""))
        status = str(cell.get("status", "unknown"))
        out.append(
            {
                "kind": "matrix_cell",
                "bbox": _clamp_bbox(bbox),
                "ocr_text": f"[矩阵格 行={row_label} 列={col_label} 状态={status}]",
                "meta": {
                    "row_index": cell.get("row_index"),
                    "col_index": cell.get("col_index"),
                    "row_label": row_label,
                    "col_label": col_label,
                    "cell_status": status,
                },
            }
        )
    return out


def extract_shape_and_region_candidates(visual_output: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract low-priority geometry shapes and label boxes for non-text target generalization."""
    out: list[dict[str, Any]] = []
    for idx, sh in enumerate(visual_output.get("geometry_shapes") or []):
        bbox = sh.get("bbox")
        if not contracts.bbox_ok(bbox):
            continue
        out.append(
            {
                "kind": "geometry_shape",
                "bbox": _clamp_bbox(bbox),
                "ocr_text": None,
                "meta": {
                    "shape_index": idx,
                    "shape": sh.get("shape"),
                    "color": sh.get("color"),
                    "dots_inside_count": sh.get("dots_inside_count"),
                },
            }
        )
    return out


def _pad_text_line_bbox(bbox: list[float], v_pad_frac: float = 0.15, h_pad_frac: float = 0.01) -> list[float]:
    """Expand ink-tight OCR text bbox slightly to match standard line-height bounding box."""
    x1, y1, x2, y2 = bbox
    w = max(1e-6, x2 - x1)
    h = max(1e-6, y2 - y1)
    return _clamp_bbox([x1 - w * h_pad_frac, y1 - h * v_pad_frac, x2 + w * h_pad_frac, y2 + h * v_pad_frac])


def snap_bbox_to_foreground(
    image: np.ndarray,
    rough_bbox: list[float],
    pad_ratio: float = 0.004,
) -> list[float]:
    """Snap a rough normalized bbox to tight non-background foreground pixels as universal fallback."""
    clamped = _clamp_bbox(rough_bbox)
    h, w = image.shape[:2]
    if h < 4 or w < 4:
        return clamped

    x1 = max(0, int(round((clamped[0] - pad_ratio) * w)))
    y1 = max(0, int(round((clamped[1] - pad_ratio) * h)))
    x2 = min(w, int(round((clamped[2] + pad_ratio) * w)))
    y2 = min(h, int(round((clamped[3] + pad_ratio) * h)))
    if x2 - x1 < 4 or y2 - y1 < 4:
        return clamped

    roi = image[y1:y2, x1:x2]
    # Estimate local background color from the 1px outer perimeter of ROI
    border = np.concatenate(
        [roi[0, :, :], roi[-1, :, :], roi[:, 0, :], roi[:, -1, :]],
        axis=0,
    )
    bg_rgb = np.median(border, axis=0).astype(np.float32)
    diff = np.max(np.abs(roi.astype(np.float32) - bg_rgb), axis=2)
    fg = diff > 22.0

    ys, xs = np.where(fg)
    if ys.size < 8:
        return clamped

    margin_px = 2
    sx1 = max(0, x1 + int(xs.min()) - margin_px)
    sy1 = max(0, y1 + int(ys.min()) - margin_px)
    sx2 = min(w, x1 + int(xs.max()) + 1 + margin_px)
    sy2 = min(h, y1 + int(ys.max()) + 1 + margin_px)
    if sx2 <= sx1 or sy2 <= sy1:
        return clamped

    return _clamp_bbox([sx1 / float(w), sy1 / float(h), sx2 / float(w), sy2 / float(h)])


def _render_som_image(image: np.ndarray, candidates: list[dict[str, Any]]) -> bytes:
    """Render numbered Set-of-Mark (SoM) overlay PNG bytes in memory without obscuring text."""
    pil_img = Image.fromarray(image).convert("RGB")
    draw = ImageDraw.Draw(pil_img)
    w, h = pil_img.size

    try:
        font = ImageFont.truetype("arial.ttf", max(14, int(min(w, h) * 0.015)))
    except Exception:
        font = ImageFont.load_default()

    palette = {
        "text_line": (0, 114, 206),            # crisp blue
        "occlusion": (220, 38, 38),            # red
        "merged_occluded_line": (147, 51, 234), # purple
        "matrix_cell": (16, 145, 78),          # green
        "geometry_shape": (217, 119, 6),       # amber
    }

    for cand in candidates:
        cid = cand["cid"]
        kind = cand["kind"]
        color = palette.get(kind, (0, 114, 206))
        x1, y1, x2, y2 = cand["bbox"]
        px1, py1 = int(round(x1 * w)), int(round(y1 * h))
        px2, py2 = int(round(x2 * w)), int(round(y2 * h))

        width = 3 if kind == "merged_occluded_line" else 2
        draw.rectangle([px1, py1, px2, py2], outline=color, width=width)

        # Place label badge slightly outside top-left (or top-right for merged lines) to avoid overlap
        label = f"[{cid}]"
        tb = draw.textbbox((0, 0), label, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        if kind == "merged_occluded_line":
            lx = min(w - tw - 4, px2 + 2)
            ly = max(0, py1)
        else:
            lx = max(0, px1 - tw - 4) if px1 > tw + 6 else px1
            ly = max(0, py1 - th - 2) if py1 > th + 4 else py1
        draw.rectangle([lx, ly, lx + tw + 4, ly + th + 2], fill=color)
        draw.text((lx + 2, ly + 1), label, fill=(255, 255, 255), font=font)

    buf = io.BytesIO()
    pil_img.save(buf, format="PNG")
    return buf.getvalue()


def build_som_candidate_pool(
    image: np.ndarray,
    visual_output: dict[str, Any],
    material_id: str,
    page_index: int,
    target_hint: str | None = None,
) -> dict[str, Any]:
    """Assemble Tray 2 SoMCandidatePool with unified C0..CN ids and rendered SoM PNG bytes."""
    del target_hint
    h, w = image.shape[:2]
    ocr_lines = visual_output.get("ocr_lines") or []
    label_boxes = visual_output.get("label_boxes") or []

    # 1. Detect solid-gray occlusions and merge with diagonal-stripe occlusions
    solid_occs = detect_solid_gray_occlusions(image, label_boxes=label_boxes)
    all_occs = _dedup_occlusions(visual_output.get("occlusions") or [], solid_occs)

    # 2. Same-line text + occlusion merged candidates
    merged_occs = merge_same_line_text_and_occlusion(ocr_lines, all_occs)

    # 3. Matrix cells & geometry shapes
    matrix_cands = extract_matrix_cell_candidates(visual_output.get("matrix_grid"))
    shape_cands = extract_shape_and_region_candidates(visual_output)

    raw_candidates: list[dict[str, Any]] = []
    for line in ocr_lines:
        bbox = line.get("bbox")
        if not contracts.bbox_ok(bbox):
            continue
        raw_candidates.append(
            {
                "kind": "text_line",
                "bbox": _pad_text_line_bbox(bbox),
                "ocr_text": line.get("text", ""),
                "meta": {"conf": line.get("conf"), "line_id": line.get("line_id")},
            }
        )

    for occ in all_occs:
        raw_candidates.append(
            {
                "kind": "occlusion",
                "bbox": _clamp_bbox(occ["bbox"]),
                "ocr_text": None,
                "meta": {"occ_id": occ.get("occ_id"), "pattern": occ.get("pattern", "unknown")},
            }
        )

    for mc in merged_occs:
        mc_copy = dict(mc)
        mc_copy["bbox"] = _pad_text_line_bbox(mc["bbox"], v_pad_frac=0.12, h_pad_frac=0.005)
        raw_candidates.append(mc_copy)
    raw_candidates.extend(matrix_cands)
    raw_candidates.extend(shape_cands)

    kind_rank = {
        "text_line": 0,
        "occlusion": 1,
        "merged_occluded_line": 2,
        "matrix_cell": 3,
        "geometry_shape": 4,
    }
    raw_candidates.sort(
        key=lambda c: (
            round(c["bbox"][1], 3),
            round(c["bbox"][0], 3),
            kind_rank.get(c["kind"], 9),
        )
    )

    candidates: list[dict[str, Any]] = []
    for idx, c in enumerate(raw_candidates):
        candidates.append(
            {
                "cid": f"C{idx}",
                "kind": c["kind"],
                "bbox": c["bbox"],
                "ocr_text": c["ocr_text"],
                "meta": c["meta"],
            }
        )

    som_bytes = _render_som_image(image, candidates)
    return {
        "material_id": material_id,
        "page_index": page_index,
        "image_size": [w, h],
        "candidates": candidates,
        "som_image_bytes": som_bytes,
    }
