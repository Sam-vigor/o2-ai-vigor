"""Deterministic occlusion, connector, geometric shape, color, and spatial measurement tools (Module 3).

Pure deterministic OpenCV/NumPy implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np

from engine.capabilities.carrier_spatial import _segment_intersects_aabb


def detect_diagonal_occlusions(image: np.ndarray) -> list[dict[str, Any]]:
    """Detect hatched/striped gray occlusion stickers (distinct from thin connectors & text)."""
    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV)

    # Occlusion stickers are medium-gray/tan hatched blocks (gray in 120..218, low saturation)
    mid_gray = ((gray >= 115) & (gray <= 218) & (hsv[:, :, 1] < 55)).astype(np.uint8) * 255

    # Hatching exhibits strong high-frequency edge texture inside the patch
    edges = cv2.Canny(gray, 40, 120)
    kernel_density = np.ones((15, 15), np.float32) / 225.0
    edge_density = cv2.filter2D((edges > 0).astype(np.float32), -1, kernel_density)
    gray_density = cv2.filter2D((mid_gray > 0).astype(np.float32), -1, kernel_density)

    hatched_mask = ((edge_density >= 0.08) & (gray_density >= 0.55)).astype(np.uint8) * 255
    close_k = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
    hatched_mask = cv2.morphologyEx(hatched_mask, cv2.MORPH_CLOSE, close_k)

    contours, _ = cv2.findContours(hatched_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    occlusions: list[dict[str, Any]] = []
    min_area = max(350.0, 0.0012 * float(h * w))

    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bw * bh < min_area or bw < 18 or bh < 14:
            continue
        # Exclude very thin long lines (connectors / borders)
        aspect = max(bw / float(bh), bh / float(bw))
        if aspect > 18.0:
            continue
        x1 = round(max(0.0, x / float(w)), 6)
        y1 = round(max(0.0, y / float(h)), 6)
        x2 = round(min(1.0, (x + bw) / float(w)), 6)
        y2 = round(min(1.0, (y + bh) / float(h)), 6)
        if x1 >= x2 or y1 >= y2:
            continue
        occlusions.append(
            {
                "occ_id": f"occ_{len(occlusions)}",
                "bbox": [x1, y1, x2, y2],
                "pattern": "diagonal_stripe",
            }
        )

    occlusions.sort(key=lambda o: (round(o["bbox"][1], 3), round(o["bbox"][0], 3)))
    for idx, o in enumerate(occlusions):
        o["occ_id"] = f"occ_{idx}"
    return occlusions


def detect_solid_gray_occlusions(
    image: np.ndarray,
    label_boxes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Detect uniform solid-gray rectangular occlusion patches distinct from page/label backgrounds."""
    del label_boxes
    h, w = image.shape[:2]
    if h < 16 or w < 16:
        return []

    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV)

    mask = ((gray >= 70) & (gray <= 208) & (hsv[:, :, 1] < 38)).astype(np.uint8) * 255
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
        if y / float(h) < 0.12 or (y + bh) / float(h) > 0.90:
            continue
        aspect = max(bw / float(bh), bh / float(bw))
        if aspect > 16.0:
            continue

        area = cv2.contourArea(cnt)
        fill_ratio = area / float(max(1, bw * bh))
        if fill_ratio < 0.84:
            continue

        pad_x = min(4, max(1, bw // 8))
        pad_y = min(4, max(1, bh // 8))
        interior = gray[y + pad_y : y + bh - pad_y, x + pad_x : x + bw - pad_x]
        if interior.size == 0 or float(np.std(interior)) > 14.0:
            continue
        interior_mean = float(np.mean(interior))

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

        x1 = round(max(0.0, x / float(w)), 6)
        y1 = round(max(0.0, y / float(h)), 6)
        x2 = round(min(1.0, (x + bw) / float(w)), 6)
        y2 = round(min(1.0, (y + bh) / float(h)), 6)
        if x1 >= x2 or y1 >= y2:
            continue
        occlusions.append(
            {
                "occ_id": f"solid_occ_{len(occlusions)}",
                "bbox": [x1, y1, x2, y2],
                "pattern": "solid_gray",
            }
        )

    occlusions.sort(key=lambda o: (round(o["bbox"][1], 3), round(o["bbox"][0], 3)))
    for idx, o in enumerate(occlusions):
        o["occ_id"] = f"solid_occ_{idx}"
    return occlusions


def detect_thin_connectors(
    image: np.ndarray,
    label_boxes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Detect thin connector line segments (e.g. tag string/wire) and flag needs_verify=True."""
    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 50, 150)

    min_len = max(25, int(min(h, w) * 0.04))
    raw_lines = cv2.HoughLinesP(
        edges,
        rho=1,
        theta=np.pi / 180.0,
        threshold=45,
        minLineLength=min_len,
        maxLineGap=8,
    )
    if raw_lines is None:
        return []

    box_rects = [b["bbox"] for b in (label_boxes or [])]
    connectors: list[dict[str, Any]] = []

    for seg in np.asarray(raw_lines).reshape(-1, 4):
        lx1, ly1, lx2, ly2 = [int(v) for v in seg]
        dx = lx2 - lx1
        dy = ly2 - ly1
        length = math.hypot(dx, dy)
        angle_deg = abs(math.degrees(math.atan2(dy, dx))) % 180.0

        # Skip pure page-edge border lines near outer margin
        nx1, ny1, nx2, ny2 = lx1 / float(w), ly1 / float(h), lx2 / float(w), ly2 / float(h)
        if (
            (ny1 < 0.08 and ny2 < 0.08)
            or (ny1 > 0.90 and ny2 > 0.90)
            or (nx1 < 0.06 and nx2 < 0.06)
            or (nx1 > 0.94 and nx2 > 0.94)
        ):
            continue

        # Diagonal or inter-box connectors are strong candidates
        is_diagonal = 8.0 < angle_deg < 82.0 or 98.0 < angle_deg < 172.0
        touches_box = False
        for bx1, by1, bx2, by2 in box_rects:
            # Check if one endpoint is near a box border and the other is outside
            p1_in = (bx1 - 0.02 <= nx1 <= bx2 + 0.02) and (by1 - 0.02 <= ny1 <= by2 + 0.02)
            p2_in = (bx1 - 0.02 <= nx2 <= bx2 + 0.02) and (by1 - 0.02 <= ny2 <= by2 + 0.02)
            if p1_in != p2_in:
                touches_box = True
                break

        if not (is_diagonal or touches_box):
            continue

        bx1_n, bx2_n = min(nx1, nx2), max(nx1, nx2)
        by1_n, by2_n = min(ny1, ny2), max(ny1, ny2)
        bbox = [
            round(max(0.0, bx1_n - 0.005), 6),
            round(max(0.0, by1_n - 0.005), 6),
            round(min(1.0, bx2_n + 0.005), 6),
            round(min(1.0, by2_n + 0.005), 6),
        ]
        if bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
            continue
        connectors.append(
            {
                "connector_id": f"conn_{len(connectors)}",
                "segment": [round(nx1, 6), round(ny1, 6), round(nx2, 6), round(ny2, 6)],
                "bbox": bbox,
                "length_px": round(length, 2),
                "needs_verify": True,
            }
        )
        if len(connectors) >= 12:
            break

    return connectors


def _classify_color(rgb_pixels: np.ndarray) -> str:
    if rgb_pixels.size == 0:
        return "unknown"
    mean_rgb = rgb_pixels.mean(axis=0)
    r, g, b = float(mean_rgb[0]), float(mean_rgb[1]), float(mean_rgb[2])
    hsv_px = cv2.cvtColor(np.uint8([[mean_rgb]]), cv2.COLOR_RGB2HSV)[0, 0]
    hue, sat, val = int(hsv_px[0]), int(hsv_px[1]), int(hsv_px[2])
    if sat < 35:
        return "black" if val < 95 else ("gray" if val < 210 else "white")
    if 95 <= hue <= 135 or (b > r + 35 and b > g + 15):
        return "blue"
    if 18 <= hue <= 40 or (r > 180 and g > 160 and b < 110):
        return "yellow"
    if hue <= 12 or hue >= 165:
        return "red"
    if 41 <= hue <= 90:
        return "green"
    return "other"


def detect_shapes_and_colors(
    image: np.ndarray,
    is_grayscale_hint: bool | None = None,
) -> dict[str, Any]:
    """Detect grayscale status plus hollow circles, solid dots, triangles (with inside dot count),
    stars, and squares with normalized bboxes, centers, colors, and heights.
    """
    h, w = image.shape[:2]
    hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV)
    # Exclude tiny anti-aliasing artifacts; measure fraction of clearly chromatic pixels
    chromatic_ratio = float(np.count_nonzero((hsv[:, :, 1] > 45) & (hsv[:, :, 2] > 40))) / float(
        max(1, h * w)
    )
    detected_gray = chromatic_ratio < 0.0008
    is_grayscale = is_grayscale_hint if is_grayscale_hint is not None else detected_gray

    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    # Dark or strongly colored foreground mask
    fg = ((gray < 170) | (hsv[:, :, 1] > 70)).astype(np.uint8) * 255
    contours, hierarchy = cv2.findContours(fg, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)

    shapes: list[dict[str, Any]] = []
    triangles: list[tuple[int, np.ndarray]] = []
    dots: list[tuple[int, tuple[float, float]]] = []

    img_area = float(h * w)
    hier = hierarchy[0] if hierarchy is not None else None

    for idx, cnt in enumerate(contours):
        x, y, bw, bh = cv2.boundingRect(cnt)
        # Skip outer frame, tiny noise, and header/footer bars
        if bw < 10 or bh < 10:
            continue
        if bw > 0.78 * w or bh > 0.72 * h:
            continue
        if (y + bh) / float(h) < 0.14 or y / float(h) > 0.88:
            continue

        area = cv2.contourArea(cnt)
        if area < 80.0 or area > 0.45 * img_area:
            continue

        peri = cv2.arcLength(cnt, True)
        if peri <= 0.0:
            continue
        circularity = 4.0 * math.pi * area / (peri * peri)
        approx = cv2.approxPolyDP(cnt, 0.03 * peri, True)
        aspect = bw / float(bh)
        hull = cv2.convexHull(cnt)
        hull_area = cv2.contourArea(hull)
        solidity = area / hull_area if hull_area > 0 else 0.0

        # Sample pixels on the contour foreground for color
        cnt_mask = np.zeros((bh, bw), dtype=np.uint8)
        shifted = cnt - np.array([[x, y]])
        cv2.drawContours(cnt_mask, [shifted], -1, 255, thickness=-1)
        roi_fg = fg[y : y + bh, x : x + bw]
        roi_rgb = image[y : y + bh, x : x + bw]
        fg_pixels = roi_rgb[(cnt_mask > 0) & (roi_fg > 0)]
        color = _classify_color(fg_pixels)

        # Check hollow vs solid using inner 45% center region
        cx_px = x + bw / 2.0
        cy_px = y + bh / 2.0
        ir_x = max(2, int(bw * 0.2))
        ir_y = max(2, int(bh * 0.2))
        center_patch = fg[
            max(0, int(cy_px) - ir_y) : min(h, int(cy_px) + ir_y),
            max(0, int(cx_px) - ir_x) : min(w, int(cx_px) + ir_x),
        ]
        center_fill = float(np.count_nonzero(center_patch)) / float(max(1, center_patch.size))

        # Skip child inner-hole contour of an already-parented hollow shape
        parent_idx = int(hier[idx][3]) if hier is not None else -1
        if parent_idx != -1:
            px, py, pbw, pbh = cv2.boundingRect(contours[parent_idx])
            if abs(pbw - bw) <= 24 and abs(pbh - bh) <= 24 and pbw < 0.78 * w:
                continue

        shape_type: str | None = None
        if len(approx) == 3 and solidity > 0.80 and bw >= 35 and bh >= 35:
            shape_type = "triangle"
        elif circularity >= 0.78 and 0.80 <= aspect <= 1.25:
            if center_fill < 0.25 and bw >= 24:
                shape_type = "hollow_circle"
            elif center_fill >= 0.65:
                shape_type = "solid_circle"
        elif 8 <= len(approx) <= 14 and 0.35 <= solidity <= 0.72 and 0.75 <= aspect <= 1.30:
            shape_type = "star"
        elif len(approx) == 4 and 0.85 <= aspect <= 1.18 and 24 <= bw <= 260 and solidity > 0.85:
            shape_type = "square"

        if shape_type is None:
            continue

        bbox = [
            round(max(0.0, x / float(w)), 6),
            round(max(0.0, y / float(h)), 6),
            round(min(1.0, (x + bw) / float(w)), 6),
            round(min(1.0, (y + bh) / float(h)), 6),
        ]
        shape_entry: dict[str, Any] = {
            "shape": shape_type,
            "color": color,
            "center": [round(cx_px / float(w), 6), round(cy_px / float(h), 6)],
            "bbox": bbox,
            "height": round(bh / float(h), 6),
            "width": round(bw / float(w), 6),
        }
        shape_idx = len(shapes)
        shapes.append(shape_entry)
        if shape_type == "triangle":
            triangles.append((shape_idx, cnt))
        elif shape_type == "solid_circle":
            dots.append((shape_idx, (cx_px, cy_px)))

    # Attach dots_inside_count to every detected triangle using pointPolygonTest
    for tri_idx, tri_cnt in triangles:
        inside = 0
        for _, (dx_px, dy_px) in dots:
            if cv2.pointPolygonTest(tri_cnt, (dx_px, dy_px), False) > 0:
                inside += 1
        shapes[tri_idx]["dots_inside_count"] = inside

    return {
        "is_grayscale": bool(is_grayscale),
        "chromatic_ratio": round(chromatic_ratio, 6),
        "shapes": shapes,
    }


def measure_spatial_relations(
    shapes: list[dict[str, Any]],
    ocr_lines: list[dict[str, Any]],
    cut_lines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure deterministic 2D geometric measurements over detected shapes, text lines, and cut lines."""
    upper_half_shapes = [s for s in shapes if s["center"][1] <= 0.5]

    circles = [s for s in shapes if s["shape"] in ("hollow_circle", "solid_circle")]
    squares = [s for s in shapes if s["shape"] == "square"]
    circle_left_of_square: bool | None = None
    if circles and squares:
        circle_left_of_square = circles[0]["center"][0] < squares[0]["center"][0]

    # Mark-to-text height ratio (largest non-dot mark vs model text line if present)
    mark_to_text_ratio: float | None = None
    model_lines = [l for l in ocr_lines if "型号" in l.get("text", "")]
    if shapes and model_lines:
        max_mark_h = max(s["height"] for s in shapes)
        text_h = model_lines[0]["bbox"][3] - model_lines[0]["bbox"][1]
        if text_h > 0:
            mark_to_text_ratio = round(max_mark_h / text_h, 4)

    cut_intersections: list[dict[str, Any]] = []
    for cl in cut_lines or []:
        seg = cl.get("segment")
        if not isinstance(seg, list) or len(seg) != 4:
            continue
        x1, y1, x2, y2 = [float(v) for v in seg]
        for line in ocr_lines:
            bx1, by1, bx2, by2 = [float(v) for v in line["bbox"]]
            if _segment_intersects_aabb(x1, y1, x2, y2, bx1, by1, bx2, by2):
                cut_intersections.append(
                    {
                        "line_id": line["line_id"],
                        "text": line["text"],
                        "bbox": line["bbox"],
                    }
                )

    return {
        "upper_half_count": len(upper_half_shapes),
        "circle_left_of_square": circle_left_of_square,
        "mark_to_text_height_ratio": mark_to_text_ratio,
        "cut_line_intersections": cut_intersections,
    }
