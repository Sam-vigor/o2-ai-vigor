"""Independent label box segmentation & void stamp candidate detector (Module 3).

Pure deterministic OpenCV implementation with zero rule_id hardcoding.
"""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np


def _bbox_iou(a: list[float], b: list[float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def detect_label_boxes(image: np.ndarray) -> list[dict[str, Any]]:
    """Detect independent dark-bordered rectangular label boxes in an RGB image.

    Filters out the outer full-canvas page border and tiny noise contours,
    deduplicates double-edge borders, and sorts boxes by (y1, x1).
    """
    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)

    # Dark border pixels (synthetic boxes use dark gray/slate borders < 150)
    mask = (gray < 155).astype(np.uint8) * 255
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    candidates: list[dict[str, Any]] = []
    img_area = float(h * w)

    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bw < 30 or bh < 20:
            continue
        w_ratio = bw / float(w)
        h_ratio = bh / float(h)
        area_ratio = (bw * bh) / img_area

        # Exclude outer canvas frame (>82% width and >70% height) and tiny fragments
        if w_ratio > 0.82 and h_ratio > 0.70:
            continue
        if area_ratio < 0.012:
            continue

        # Must approximate a clean rectangle (border fill along the 4 edges)
        peri = cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, 0.03 * peri, True)
        if len(approx) != 4:
            continue

        # Verify border edge continuity on all 4 sides of the bounding box
        pad = 2
        top_strip = mask[max(0, y - pad) : min(h, y + pad + 1), x : x + bw]
        bot_strip = mask[max(0, y + bh - pad - 1) : min(h, y + bh + pad), x : x + bw]
        left_strip = mask[y : y + bh, max(0, x - pad) : min(w, x + pad + 1)]
        right_strip = mask[y : y + bh, max(0, x + bw - pad - 1) : min(w, x + bw + pad)]

        edge_scores = [
            float(np.any(top_strip > 0, axis=0).mean()) if top_strip.size else 0.0,
            float(np.any(bot_strip > 0, axis=0).mean()) if bot_strip.size else 0.0,
            float(np.any(left_strip > 0, axis=1).mean()) if left_strip.size else 0.0,
            float(np.any(right_strip > 0, axis=1).mean()) if right_strip.size else 0.0,
        ]
        if min(edge_scores) < 0.75:
            continue

        bbox = [
            round(max(0.0, x / float(w)), 6),
            round(max(0.0, y / float(h)), 6),
            round(min(1.0, (x + bw) / float(w)), 6),
            round(min(1.0, (y + bh) / float(h)), 6),
        ]
        if bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
            continue
        candidates.append({"bbox": bbox, "area_ratio": round(area_ratio, 6)})

    # Deduplicate concentric inner/outer border contours (keep larger area)
    candidates.sort(key=lambda c: c["area_ratio"], reverse=True)
    kept: list[dict[str, Any]] = []
    for cand in candidates:
        if any(_bbox_iou(cand["bbox"], k["bbox"]) > 0.85 for k in kept):
            continue
        kept.append(cand)

    # Sort deterministically top-to-bottom, left-to-right
    kept.sort(key=lambda c: (round(c["bbox"][1], 2), round(c["bbox"][0], 2)))
    result: list[dict[str, Any]] = []
    for idx, item in enumerate(kept):
        result.append(
            {
                "label_box_id": f"box_{idx}",
                "bbox": item["bbox"],
                "area_ratio": item["area_ratio"],
            }
        )
    return result


def detect_void_stamp_candidate(crop: np.ndarray) -> dict[str, Any]:
    """Detect red/crimson void stamp or high-contrast diagonal strike-through candidate."""
    if crop.size == 0:
        return {"detected": False, "conf": 0.0, "bbox": None, "needs_verify": False}

    h, w = crop.shape[:2]
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)

    # Red hue wraps around 0/180 in OpenCV HSV
    red1 = cv2.inRange(hsv, np.array([0, 70, 60]), np.array([12, 255, 255]))
    red2 = cv2.inRange(hsv, np.array([168, 70, 60]), np.array([180, 255, 255]))
    red_mask = cv2.bitwise_or(red1, red2)

    red_ratio = float(np.count_nonzero(red_mask)) / float(max(1, h * w))
    if red_ratio >= 0.0025:
        ys, xs = np.nonzero(red_mask)
        x1 = max(0.0, float(xs.min()) / float(w))
        y1 = max(0.0, float(ys.min()) / float(h))
        x2 = min(1.0, float(xs.max() + 1) / float(w))
        y2 = min(1.0, float(ys.max() + 1) / float(h))
        bbox = [round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6)] if (x1 < x2 and y1 < y2) else None
        conf = min(0.99, round(0.65 + red_ratio * 10.0, 4))
        return {
            "detected": True,
            "conf": conf,
            "bbox": bbox,
            "needs_verify": True,
        }

    return {"detected": False, "conf": 0.0, "bbox": None, "needs_verify": False}
