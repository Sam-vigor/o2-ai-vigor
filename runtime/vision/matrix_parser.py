"""Component correspondence matrix grid parser (Module 3).

Detects horizontal/vertical grid lines, binds row headers (left) and column
headers (top) via OCR coordinates, and classifies every cell into:
- 'present' (solid dark dot)
- 'absent' (blank cell)
- 'unreadable' (hatched/striped cell)
Never guesses by metadata array order; emits exact normalized cell bboxes for annotate.
"""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np


def _cluster_positions(indices: np.ndarray, gap: int = 8) -> list[int]:
    if indices.size == 0:
        return []
    groups: list[list[int]] = [[int(indices[0])]]
    for val in indices[1:]:
        iv = int(val)
        if iv - groups[-1][-1] <= gap:
            groups[-1].append(iv)
        else:
            groups.append([iv])
    return [int(round(sum(g) / len(g))) for g in groups]


def _classify_matrix_cell(cell_rgb: np.ndarray) -> str:
    """Classify cropped matrix cell interior as 'present', 'absent', or 'unreadable'."""
    ch, cw = cell_rgb.shape[:2]
    if ch < 8 or cw < 8:
        return "unreadable"

    # Inset by 10% on each side to exclude cell grid borders
    mx = max(3, int(cw * 0.10))
    my = max(3, int(ch * 0.10))
    inner = cell_rgb[my : ch - my, mx : cw - mx]
    if inner.size == 0:
        return "unreadable"

    gray = cv2.cvtColor(inner, cv2.COLOR_RGB2GRAY)
    mean_gray = float(gray.mean())

    # 1. Hatched / striped unreadable cell: gray background (<225) with high edge density
    edges = cv2.Canny(gray, 35, 110)
    edge_ratio = float(np.count_nonzero(edges)) / float(max(1, edges.size))
    mid_gray_ratio = float(np.count_nonzero((gray >= 100) & (gray <= 220))) / float(max(1, gray.size))
    if (mean_gray < 225.0 and mid_gray_ratio > 0.35) or edge_ratio > 0.08:
        return "unreadable"

    # 2. Solid dark dot ('present'): compact dark blob on white background
    dark_mask = (gray < 100).astype(np.uint8) * 255
    dark_ratio = float(np.count_nonzero(dark_mask)) / float(max(1, dark_mask.size))
    if dark_ratio < 0.002:
        return "absent"

    contours, _ = cv2.findContours(dark_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < 20.0:
            continue
        peri = cv2.arcLength(cnt, True)
        if peri <= 0:
            continue
        circ = 4.0 * np.pi * area / (peri * peri)
        if circ >= 0.65:
            return "present"

    return "unreadable" if dark_ratio > 0.05 else "absent"


def parse_component_matrix(
    image: np.ndarray,
    ocr_lines: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Detect and parse a component-model correspondence matrix grid, or return None if absent."""
    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)

    # Grid lines are dark strokes (< 165)
    dark = (gray < 165).astype(np.uint8) * 255

    # Extract long horizontal and vertical grid lines morphologically
    h_len = max(60, int(w * 0.25))
    v_len = max(60, int(h * 0.25))
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len))

    h_lines = cv2.morphologyEx(dark, cv2.MORPH_OPEN, h_kernel)
    v_lines = cv2.morphologyEx(dark, cv2.MORPH_OPEN, v_kernel)

    # Exclude extreme outer page frame (~5% horizontal, ~8.8% vertical)
    margin_x = int(w * 0.055)
    margin_y = int(h * 0.088)
    h_inner = h_lines.copy()
    v_inner = v_lines.copy()
    h_inner[:margin_y, :] = 0
    h_inner[h - margin_y :, :] = 0
    v_inner[:, :margin_x] = 0
    v_inner[:, w - margin_x :] = 0

    # Keep only grid lines that intersect at least 2 perpendicular lines
    intersections = cv2.bitwise_and(
        cv2.dilate(h_inner, np.ones((5, 5), np.uint8)),
        cv2.dilate(v_inner, np.ones((5, 5), np.uint8)),
    )
    row_proj = np.count_nonzero(h_inner, axis=1)
    col_proj = np.count_nonzero(v_inner, axis=0)

    ys_cand = _cluster_positions(np.where(row_proj > int(w * 0.25))[0], gap=10)
    xs_cand = _cluster_positions(np.where(col_proj > int(h * 0.25))[0], gap=10)

    ys = [
        y
        for y in ys_cand
        if sum(1 for x in xs_cand if np.any(intersections[max(0, y - 4) : min(h, y + 5), max(0, x - 4) : min(w, x + 5)] > 0)) >= 2
    ]
    xs = [
        x
        for x in xs_cand
        if sum(1 for y in ys if np.any(intersections[max(0, y - 4) : min(h, y + 5), max(0, x - 4) : min(w, x + 5)] > 0)) >= 2
    ]

    if len(ys) < 3 or len(xs) < 3:
        return None

    # Grid bounds normalized
    grid_x1_n = xs[0] / float(w)
    grid_y1_n = ys[0] / float(h)
    grid_x2_n = xs[-1] / float(w)
    grid_y2_n = ys[-1] / float(h)

    from runtime.vision.ocr_engine import extract_ocr_lines

    # Match row headers (OCR lines located to the left of grid_x1_n; crop fallback for short tokens like 'T1')
    row_labels: list[str] = []
    for r in range(len(ys) - 1):
        ry1_n = ys[r] / float(h)
        ry2_n = ys[r + 1] / float(h)
        candidates = []
        for line in ocr_lines:
            lx1, ly1, lx2, ly2 = line["bbox"]
            lcy = (ly1 + ly2) / 2.0
            if lx2 <= grid_x1_n + 0.02 and ry1_n <= lcy <= ry2_n:
                candidates.append((abs(grid_x1_n - lx2), line["text"].strip()))
        if not candidates and grid_x1_n > 0.08:
            crop_lines = extract_ocr_lines(
                image,
                region_bbox=[max(0.055, grid_x1_n - 0.14), ry1_n, max(0.06, grid_x1_n - 0.005), ry2_n],
            )
            for line in crop_lines:
                lx1, ly1, lx2, ly2 = line["bbox"]
                candidates.append((abs(grid_x1_n - lx2), line["text"].strip()))
        candidates.sort(key=lambda t: t[0])
        row_labels.append(candidates[0][1] if candidates else f"row_{r}")

    # Match column headers (OCR lines located directly above grid_y1_n; crop fallback if missed)
    col_labels: list[str] = []
    for c in range(len(xs) - 1):
        cx1_n = xs[c] / float(w)
        cx2_n = xs[c + 1] / float(w)
        candidates = []
        for line in ocr_lines:
            lx1, ly1, lx2, ly2 = line["bbox"]
            lcx = (lx1 + lx2) / 2.0
            if ly2 <= grid_y1_n + 0.02 and ly1 >= max(0.0, grid_y1_n - 0.10) and cx1_n <= lcx <= cx2_n:
                candidates.append((abs(grid_y1_n - ly2), line["text"].strip()))
        if not candidates and grid_y1_n > 0.12:
            crop_lines = extract_ocr_lines(
                image,
                region_bbox=[cx1_n, max(0.08, grid_y1_n - 0.08), cx2_n, max(0.09, grid_y1_n - 0.005)],
            )
            for line in crop_lines:
                lx1, ly1, lx2, ly2 = line["bbox"]
                candidates.append((abs(grid_y1_n - ly2), line["text"].strip()))
        candidates.sort(key=lambda t: t[0])
        col_labels.append(candidates[0][1] if candidates else f"col_{c}")

    cells: list[dict[str, Any]] = []
    present_pairs: dict[str, list[str]] = {}
    unreadable_cells: list[dict[str, Any]] = []

    for r in range(len(ys) - 1):
        for c in range(len(xs) - 1):
            y1_px, y2_px = ys[r], ys[r + 1]
            x1_px, x2_px = xs[c], xs[c + 1]
            cell_rgb = image[y1_px:y2_px, x1_px:x2_px]
            status = _classify_matrix_cell(cell_rgb)
            cell_bbox = [
                round(x1_px / float(w), 6),
                round(y1_px / float(h), 6),
                round(x2_px / float(w), 6),
                round(y2_px / float(h), 6),
            ]
            r_label = row_labels[r]
            c_label = col_labels[c]
            cell_obj = {
                "row_index": r,
                "col_index": c,
                "row_label": r_label,
                "col_label": c_label,
                "status": status,
                "bbox": cell_bbox,
            }
            cells.append(cell_obj)
            if status == "present":
                present_pairs.setdefault(r_label, []).append(c_label)
            elif status == "unreadable":
                unreadable_cells.append(cell_obj)

    return {
        "grid_bbox": [
            round(grid_x1_n, 6),
            round(grid_y1_n, 6),
            round(grid_x2_n, 6),
            round(grid_y2_n, 6),
        ],
        "rows": row_labels,
        "cols": col_labels,
        "cells": cells,
        "present_pairs": present_pairs,
        "unreadable_cells": unreadable_cells,
    }
