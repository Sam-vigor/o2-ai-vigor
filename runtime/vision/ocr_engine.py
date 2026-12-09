"""OCR text line & tight normalized bbox extractor (Module 3).

Uses RapidOCR (ONNXRuntime CPU) with exact character preservation (NEVER
auto-replaces O/0 or I/1) and flags low-confidence or confusable-char lines
with needs_verify=True for Module 4 closed-slot verification.
"""

from __future__ import annotations

import re
import os
import threading
from typing import Any

import numpy as np

from runtime.exceptions import PerceptionToolError

_OCR_LOCK = threading.Lock()
_OCR_INSTANCE: Any = None
# Only flag mixed-alphanumeric confusable strings (letters + O/0/I/1/l); pure numeric dates/IDs don't need VLM char check
_CONFUSABLE_ALNUM_RE = re.compile(r"(?=.*[A-Za-z])(?=.*[01OI])")


def _get_ocr_engine() -> Any:
    global _OCR_INSTANCE
    with _OCR_LOCK:
        if _OCR_INSTANCE is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as exc:
                raise PerceptionToolError(
                    "缺少 OCR 依赖 rapidocr-onnxruntime",
                    error_code="ERR_PERCEPTION_OCR_MISSING",
                    stage="infer.module_3_vision",
                    retryable=False,
                ) from exc
            try:
                threads = int(os.environ.get("O2_OCR_THREADS", "-1"))
                _OCR_INSTANCE = RapidOCR(intra_op_num_threads=threads, inter_op_num_threads=1)
            except Exception as exc:
                raise PerceptionToolError(
                    f"OCR 引擎初始化失败: {exc}",
                    error_code="ERR_PERCEPTION_OCR_INIT_FAILED",
                    stage="infer.module_3_vision",
                    retryable=False,
                ) from exc
        return _OCR_INSTANCE


def crop_normalized_bbox(
    image: np.ndarray,
    bbox: list[float],
    pad_ratio: float = 0.02,
) -> np.ndarray:
    """Safely crop a normalized [x1, y1, x2, y2] region with optional padding."""
    h, w = image.shape[:2]
    x1 = max(0, int(round((float(bbox[0]) - pad_ratio) * w)))
    y1 = max(0, int(round((float(bbox[1]) - pad_ratio) * h)))
    x2 = min(w, int(round((float(bbox[2]) + pad_ratio) * w)))
    y2 = min(h, int(round((float(bbox[3]) + pad_ratio) * h)))
    if x2 <= x1:
        x2 = min(w, x1 + 1)
    if y2 <= y1:
        y2 = min(h, y1 + 1)
    return image[y1:y2, x1:x2].copy()


def extract_ocr_lines(
    image: np.ndarray,
    region_bbox: list[float] | None = None,
    conf_threshold: float = 0.90,
) -> list[dict[str, Any]]:
    """Extract OCR text lines with tight full-image normalized bboxes.

    Preserves exact characters and case (never converts O/0 or I/1).
    """
    full_h, full_w = image.shape[:2]

    if region_bbox is not None:
        rx1 = max(0, int(round(float(region_bbox[0]) * full_w)))
        ry1 = max(0, int(round(float(region_bbox[1]) * full_h)))
        rx2 = min(full_w, int(round(float(region_bbox[2]) * full_w)))
        ry2 = min(full_h, int(round(float(region_bbox[3]) * full_h)))
        if rx2 <= rx1 or ry2 <= ry1:
            return []
        target_img = image[ry1:ry2, rx1:rx2]
        offset_x, offset_y = rx1, ry1
    else:
        target_img = image
        offset_x, offset_y = 0, 0

    engine = _get_ocr_engine()
    try:
        # RapidOCR accepts RGB/BGR numpy array
        result, _ = engine(target_img)
    except Exception as exc:
        raise PerceptionToolError(
            f"OCR 识别执行异常: {exc}",
            error_code="ERR_PERCEPTION_OCR_CRASH",
            stage="infer.module_3_vision",
            retryable=False,
        ) from exc

    if not result:
        return []

    lines: list[dict[str, Any]] = []
    for idx, entry in enumerate(result):
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        poly, text, conf_raw = entry[0], str(entry[1]), entry[2]
        if not text.strip():
            continue
        try:
            conf = float(conf_raw)
        except (TypeError, ValueError):
            conf = 0.0

        xs = [float(pt[0]) + offset_x for pt in poly]
        ys = [float(pt[1]) + offset_y for pt in poly]
        x1 = max(0.0, min(1.0, min(xs) / float(full_w)))
        y1 = max(0.0, min(1.0, min(ys) / float(full_h)))
        x2 = max(0.0, min(1.0, max(xs) / float(full_w)))
        y2 = max(0.0, min(1.0, max(ys) / float(full_h)))
        if x1 >= x2 or y1 >= y2:
            continue

        has_confusable = bool(_CONFUSABLE_ALNUM_RE.search(text))
        needs_verify = (conf < conf_threshold) or has_confusable
        lines.append(
            {
                "line_id": f"line_{idx}",
                "text": text,
                "conf": round(conf, 4),
                "bbox": [round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6)],
                "has_confusable_chars": has_confusable,
                "needs_verify": needs_verify,
            }
        )

    # Sort deterministically top-to-bottom, left-to-right
    lines.sort(key=lambda item: (round(item["bbox"][1], 3), round(item["bbox"][0], 3)))
    for new_idx, item in enumerate(lines):
        item["line_id"] = f"line_{new_idx}"
    return lines
