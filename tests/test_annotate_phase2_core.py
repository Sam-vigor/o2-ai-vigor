"""Phase 2 unit tests for annotate Modules 3 & 4 (grounding_agent + status_verifier)."""

from __future__ import annotations

import json
import unittest
from typing import Any

import numpy as np

from engine.capabilities import resolve_capability
from runtime.annotate.grounding_agent import (
    build_grounding_prompt,
    ground_target_with_som,
    merge_selected_bboxes,
)
from runtime.annotate.status_verifier import (
    normalize_annotation_value,
    verify_target_status,
)


class _FakeVLMClient:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    def chat_json(self, messages: list[dict[str, Any]], temperature: float = 0.0, slot_name: str = "") -> tuple[str, dict[str, Any]]:
        del messages, temperature
        self.calls.append(slot_name)
        return self._responses.pop(0), {"total_tokens": 42}

    def chat_vision_json(self, prompt: str, image_rgb: np.ndarray, temperature: float = 0.0, slot_name: str = "") -> tuple[str, dict[str, Any]]:
        del prompt, image_rgb, temperature
        self.calls.append(slot_name)
        return self._responses.pop(0), {"total_tokens": 20}


class TestAnnotatePhase2Core(unittest.TestCase):
    def test_colon_whitespace_cleaning_and_url_case_hyphen_preservation(self) -> None:
        t_full = {"target": "提取指定材料中的型号完整文本行，包含字段名。"}
        self.assertEqual(
            normalize_annotation_value("型号 ： EDU-753", t_full, "readable", "full_field_line"),
            "型号:EDU-753",
        )
        self.assertEqual(
            normalize_annotation_value("型号 : edu-753a", t_full, "readable", "full_field_line"),
            "型号:edu-753a",
        )
        t_url = {"target": "提取指定材料中的支持地址完整文本行，包含字段名。"}
        self.assertEqual(
            normalize_annotation_value("支持地址 : https://example.com/a-B", t_url, "readable", "full_field_line"),
            "支持地址:https://example.com/a-B",
        )
        # Unreadable always forces None
        self.assertIsNone(
            normalize_annotation_value("型号:EDU-753", t_full, "unreadable", "full_field_line")
        )
        # Matrix legend extraction
        t_mat = {"target": "输出图例对应的有记录/无记录"}
        self.assertEqual(
            normalize_annotation_value(" [有记录] ", t_mat, "readable", "matrix_cell"),
            "有记录",
        )

    def test_single_target_status_verification_and_isolation(self) -> None:
        # 1. Invalid material ID (5 digits instead of 6) -> invalid_value
        t_mid = {"target": "提取指定材料中的材料编号完整文本行，包含字段名。"}
        self.assertEqual(
            verify_target_status("材料编号:QLAB-75382", "readable", t_mid, {}, resolve_capability),
            "invalid_value",
        )
        self.assertEqual(
            verify_target_status("材料编号:QLAB-753826", "readable", t_mid, {}, resolve_capability),
            "value",
        )

        # 2. Occluded sample -> unreadable
        t_model = {"target": "提取指定材料中的型号完整文本行，包含字段名。"}
        self.assertEqual(
            verify_target_status(None, "unreadable", t_model, {}, resolve_capability),
            "unreadable",
        )

        # 3. Single-target isolation: valid model line stays "value" even if rule has other checks
        compiled_rule = {
            "rule_id": "B001",
            "sop_steps": [
                {
                    "step_id": "check_material_id",
                    "capability_ref": "cap.pattern_format@1.0.0",
                    "description": "校验材料编号格式",
                    "params": {"pattern": r"^QLAB-\d{6}$"},
                }
            ],
        }
        self.assertEqual(
            verify_target_status("型号:EDU-753", "readable", t_model, compiled_rule, resolve_capability),
            "value",
        )

        # 4. Date & batch validation
        t_batch = {"target": "提取批次号完整文本行，包含字段名。"}
        self.assertEqual(
            verify_target_status("批次号:20290230-001", "readable", t_batch, {}, resolve_capability),
            "invalid_value",
        )
        self.assertEqual(
            verify_target_status("批次号:20290712-001", "readable", t_batch, {}, resolve_capability),
            "value",
        )

    def test_ground_target_with_som_and_multiline_merge(self) -> None:
        img = np.full((200, 400, 3), 255, dtype=np.uint8)
        som_pool = {
            "material_id": "m1",
            "page_index": 1,
            "image_size": [400, 200],
            "candidates": [
                {"cid": "C0", "kind": "text_line", "bbox": [0.10, 0.20, 0.50, 0.25], "ocr_text": "第一行", "meta": {}},
                {"cid": "C1", "kind": "text_line", "bbox": [0.10, 0.26, 0.45, 0.31], "ocr_text": "第二行", "meta": {}},
                {"cid": "C2", "kind": "merged_occluded_line", "bbox": [0.10, 0.40, 0.30, 0.45], "ocr_text": "型号 : [OCCLUDED]", "meta": {}},
            ],
            "som_image_bytes": b"\x89PNG\r\n\x1a\nfake",
        }
        target_row = {
            "annotation_id": "a1",
            "audit_unit_id": "u1",
            "material_id": "m1",
            "page_index": 1,
            "target": "提取完整警示文案",
        }

        msgs = build_grounding_prompt(target_row, som_pool)
        self.assertEqual(len(msgs), 2)

        # Multi-select merge test
        fake = _FakeVLMClient(
            [
                json.dumps(
                    {
                        "selected_cids": ["C0", "C1"],
                        "raw_value": "第一行第二行",
                        "visual_readability": "readable",
                        "target_kind": "phrase",
                        "fallback_bbox": None,
                    },
                    ensure_ascii=False,
                )
            ]
        )
        draft = ground_target_with_som(target_row, som_pool, img, fake)
        self.assertEqual(draft["resolved_bbox"], [0.10, 0.20, 0.50, 0.31])
        self.assertEqual(draft["raw_value"], "第一行第二行")
        self.assertEqual(draft["visual_readability"], "readable")

        # Occluded unreadable test
        fake_occ = _FakeVLMClient(
            [
                json.dumps(
                    {
                        "selected_cids": ["C2"],
                        "raw_value": None,
                        "visual_readability": "unreadable",
                        "target_kind": "full_field_line",
                        "fallback_bbox": None,
                    },
                    ensure_ascii=False,
                )
            ]
        )
        draft_occ = ground_target_with_som(target_row, som_pool, img, fake_occ)
        self.assertEqual(draft_occ["resolved_bbox"], [0.10, 0.40, 0.30, 0.45])
        self.assertIsNone(draft_occ["raw_value"])
        self.assertEqual(draft_occ["visual_readability"], "unreadable")
        self.assertIsNone(merge_selected_bboxes(["C99"], som_pool["candidates"]))


if __name__ == "__main__":
    unittest.main()
