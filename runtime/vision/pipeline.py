"""Module 3 visual toolbox orchestrator producing Tray 2 (VisualToolOutput)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.official import contracts
from runtime.vision.geometry import (
    detect_diagonal_occlusions,
    detect_shapes_and_colors,
    detect_solid_gray_occlusions,
    detect_thin_connectors,
    measure_spatial_relations,
)
from runtime.vision.label_box import detect_label_boxes, detect_void_stamp_candidate
from runtime.vision.matrix_parser import parse_component_matrix
from runtime.vision.media_io import load_material_image
from runtime.vision.ocr_engine import crop_normalized_bbox, extract_ocr_lines

ALL_VISION_TOOLS = {"label_box", "ocr", "occlusion", "connector", "geometry", "matrix"}


def _line_inside_box(line_bbox: list[float], box_bbox: list[float]) -> bool:
    cx = (line_bbox[0] + line_bbox[2]) / 2.0
    cy = (line_bbox[1] + line_bbox[3]) / 2.0
    return (
        box_bbox[0] <= cx <= box_bbox[2]
        and box_bbox[1] <= cy <= box_bbox[3]
    )


def run_visual_toolbox(
    material_item: dict[str, Any],
    requested_tools: set[str] | None = None,
    metadata_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run requested deterministic CV/OCR tools on one material and return Tray 2 VisualToolOutput."""
    tools = set(requested_tools) if requested_tools is not None else set(ALL_VISION_TOOLS)
    hints = metadata_hints or {}

    mat_id = material_item["material_id"]
    page_index = material_item["page_index"]
    media_type = material_item["media_type"]
    abs_path = Path(material_item["abs_path"])

    image = load_material_image(
        abs_path=abs_path,
        media_type=media_type,
        page_index=page_index,
        material_id=mat_id,
    )
    h, w = image.shape[:2]

    # 1. Full-page OCR (if ocr or matrix requested)
    ocr_lines: list[dict[str, Any]] = []
    if "ocr" in tools or "matrix" in tools or "geometry" in tools:
        ocr_lines = extract_ocr_lines(image)

    # 2. Label box segmentation & per-box void stamp detection
    label_boxes: list[dict[str, Any]] = []
    if "label_box" in tools or "connector" in tools:
        raw_boxes = detect_label_boxes(image)
        for box in raw_boxes:
            crop = crop_normalized_bbox(image, box["bbox"], pad_ratio=0.0)
            void_cand = detect_void_stamp_candidate(crop)
            box_lines = [l for l in ocr_lines if _line_inside_box(l["bbox"], box["bbox"])]
            # Also check OCR text inside this specific label box for "作废"
            if any("作废" in l["text"] for l in box_lines):
                void_cand = {
                    "detected": True,
                    "conf": max(float(void_cand.get("conf", 0.0)), 0.92),
                    "bbox": void_cand.get("bbox") or box["bbox"],
                    "needs_verify": True,
                }
            label_boxes.append(
                {
                    "label_box_id": box["label_box_id"],
                    "bbox": box["bbox"],
                    "area_ratio": box["area_ratio"],
                    "ocr_lines": box_lines,
                    "void_mark_candidate": void_cand,
                }
            )

    # Page-level void stamp candidate (for certificates without inner label boxes)
    page_void_cand = detect_void_stamp_candidate(image)
    if any("作废" in l["text"] for l in ocr_lines):
        page_void_cand = {
            "detected": True,
            "conf": max(float(page_void_cand.get("conf", 0.0)), 0.92),
            "bbox": page_void_cand.get("bbox"),
            "needs_verify": True,
        }

    # 3. Diagonal & solid-gray occlusion stickers (deduplicated)
    occlusions: list[dict[str, Any]] = []
    if "occlusion" in tools:
        diag_occs = detect_diagonal_occlusions(image)
        solid_occs = detect_solid_gray_occlusions(image)
        for item in diag_occs + solid_occs:
            ob = item.get("bbox")
            if not contracts.bbox_ok(ob):
                continue
            if any(contracts.iou(ob, prev["bbox"]) >= 0.5 for prev in occlusions):
                continue
            occlusions.append(dict(item))
        occlusions.sort(key=lambda o: (round(o["bbox"][1], 3), round(o["bbox"][0], 3)))
        for idx, o in enumerate(occlusions):
            o["occ_id"] = f"occ_{idx}"

    # 4. Thin connector lines
    attachments: list[dict[str, Any]] = []
    if "connector" in tools:
        attachments = detect_thin_connectors(image, label_boxes=label_boxes)

    # 5. Geometric shapes, colors, and spatial measurements
    geometry_info: dict[str, Any] = {"is_grayscale": False, "shapes": []}
    spatial_relations: dict[str, Any] = {}
    if "geometry" in tools:
        geometry_info = detect_shapes_and_colors(
            image, is_grayscale_hint=hints.get("is_grayscale")
        )
        spatial_relations = measure_spatial_relations(
            shapes=geometry_info["shapes"],
            ocr_lines=ocr_lines,
            cut_lines=attachments,
        )

    # 6. Component correspondence matrix grid
    matrix_grid: dict[str, Any] | None = None
    if "matrix" in tools:
        matrix_grid = parse_component_matrix(image, ocr_lines)

    return {
        "material_id": mat_id,
        "page_index": page_index,
        "role": material_item.get("role", ""),
        "image_size": [w, h],
        "ocr_lines": ocr_lines,
        "label_boxes": label_boxes,
        "page_void_candidate": page_void_cand,
        "occlusions": occlusions,
        "attachments": attachments,
        "geometry_shapes": geometry_info["shapes"],
        "is_grayscale": geometry_info["is_grayscale"],
        "spatial_relations": spatial_relations,
        "matrix_grid": matrix_grid,
    }
