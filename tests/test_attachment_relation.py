import copy
import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import os

import numpy as np

from runtime.attachment_relation import (
    attachment_detail_bbox, bind_verified_attachment,
    validate_attachment_observation, verify_attachment_relation,
)
from runtime.cross_verifier import DeepSeekVisionClient
from runtime.perception import extract_facts_for_task
from runtime.provenance import execution_provenance
from runtime.exceptions import PerceptionToolError
from engine.model_config import resolve_role_model
from engine.capabilities import resolve_capability
from runtime.sop_executor import execute_rule_sop
from tests.test_infer_phase3_brain import _make_b001_ctx


BOXES = [{"label_box_id": "body", "bbox": [.1, .1, .4, .8], "ocr_lines": [], "is_voided": "not_voided"},
         {"label_box_id": "tag", "bbox": [.6, .3, .9, .6], "ocr_lines": [], "is_voided": "not_voided"}]
LINES = [{"segment": [.4, .4, .6, .45], "bbox": [.39, .39, .61, .46]}]


def observed(**changes):
    row = {"verdict": "connected", "tag_box_id": "tag", "body_box_id": "body",
           "tag_contact": "visible", "body_contact": "visible", "path_status": "continuous",
           "evidence_bbox": [.38, .35, .63, .5], "reason": "Both endpoints touch their objects and the path is continuous."}
    row.update(changes)
    return row


class RecordingVision:
    model = "fake-vision"

    def __init__(self, relations):
        self.relations = relations
        self.calls = []

    def chat_vision_json(self, prompt, image, **kwargs):
        self.calls.append((prompt, image, kwargs))
        return json.dumps({"relations": self.relations}), {}


class TestAttachmentRelation(unittest.TestCase):
    def test_mode_wrapped_object_facts_preserve_match_mismatch_and_unknown(self):
        ctx, _ = _make_b001_ctx("3.0", 100)
        ctx["compiled_rule"]["sop"]["checks"] = [{
            "step_id": "ownership", "phase": "compliance", "cap_id": "cap.spatial_visual",
            "cap_version": "1.0.0", "args": {"mode": "same_label_box"},
            "on_fail": "reject", "source_quote": "Fields must belong to the same label.",
        }]
        for ids, expected in ((["a", "a"], "pass"), (["a", "b"], "reject"), (["a", None], "ambiguous")):
            for wrapped in (True, False):
                facts = {"label_box_ids": ids}
                if wrapped:
                    facts = {"same_label_box": facts}
                graph = {"bound_steps": {"ownership": {"inputs": {"visual_facts": facts}}}, "clarification_facts": {}}
                self.assertEqual(execute_rule_sop(ctx, graph, resolve_capability)["label"], expected)

    def test_occlusion_on_path_blocks_both_guessing_connected_and_guessing_detached(self):
        cover = [{"bbox": [.48, .38, .53, .48], "pattern": "solid_gray"}]
        for row in (observed(), observed(verdict="detached", path_status="broken")):
            result = validate_attachment_observation(row, BOXES, cover)
            self.assertEqual(result["verdict"], "uncertain")
            self.assertEqual(result["validation"], "connection_evidence_occluded")
        irrelevant = [{"bbox": [.05, .05, .09, .09]}]
        self.assertEqual(validate_attachment_observation(observed(), BOXES, irrelevant)["verdict"], "connected")

    def test_contact_path_and_identity_gates(self):
        self.assertEqual(validate_attachment_observation(observed(), BOXES)["verdict"], "connected")
        for change in ({"path_status": "occluded"}, {"body_contact": "unknown"},
                       {"tag_box_id": "not-in-image"}, {"body_box_id": "tag"},
                       {"evidence_bbox": [0, 0, 0, 1]}, {"reason": ""}):
            with self.subTest(change=change):
                self.assertEqual(validate_attachment_observation(observed(**change), BOXES)["verdict"], "uncertain")
        self.assertEqual(validate_attachment_observation(observed(verdict="detached", path_status="broken"), BOXES)["verdict"], "detached")
        self.assertEqual(validate_attachment_observation(observed(verdict="detached", body_contact="gap"), BOXES)["verdict"], "detached")
        self.assertEqual(validate_attachment_observation(observed(verdict="detached"), BOXES)["verdict"], "uncertain")

    def test_detail_crop_tracks_geometry_not_sample_coordinates(self):
        original = attachment_detail_bbox(BOXES, LINES)
        boxes = copy.deepcopy(BOXES)
        lines = copy.deepcopy(LINES)
        for box in boxes:
            box["bbox"] = [v + .04 for v in box["bbox"]]
        lines[0] = {k: [v + .04 for v in value] for k, value in lines[0].items()}
        translated = attachment_detail_bbox(boxes, lines)
        np.testing.assert_allclose(np.array(translated) - np.array(original), [.04] * 4)
        self.assertIsNone(attachment_detail_bbox(BOXES, []))

    def test_one_request_preserves_overview_and_detail_even_if_uncertain(self):
        image = np.zeros((200, 300, 3), dtype=np.uint8)
        client = RecordingVision([observed(verdict="uncertain", path_status="occluded")])
        result = verify_attachment_relation(image, BOXES, LINES, client)
        self.assertEqual(result["verdict"], "uncertain")
        self.assertEqual(len(client.calls), 1)
        prompt, overview, opts = client.calls[0]
        self.assertIs(overview, image)
        self.assertEqual(len(opts["additional_images"]), 1)
        self.assertLess(opts["additional_images"][0].shape[0], image.shape[0])
        self.assertIn('"segment"', prompt)
        self.assertIn('"label_box_id": "tag"', prompt)

    def test_wire_client_sends_two_images_in_one_request(self):
        client = DeepSeekVisionClient(api_key="test", model="deepseek-flash")
        with patch.object(client, "_post", return_value=("{}", {})) as post:
            client.chat_vision_json("inspect", np.zeros((20, 30, 3), dtype=np.uint8),
                                    additional_images=[np.zeros((5, 5, 3), dtype=np.uint8)])
        self.assertEqual(len(post.call_args.args[0]["messages"][0]["content"]), 3)

    def test_multi_tag_binding_cannot_borrow_or_promote_uncertainty(self):
        materials = [{"material_id": "photo", "page_index": 1, "attachment_relation": {"relations": [
            observed(), observed(tag_box_id="second_tag", verdict="uncertain", path_status="occluded")]}}]
        sop = {"checks": [{"step_id": "carrier", "cap_id": "cap.carrier_threshold"}]}
        for tag, expected in (("tag", True), ("second_tag", None), ("absent", None)):
            bound = {"carrier": {"inputs": {"on_attached_tag": True, "tag_connected": True,
                       "attachment_ref": {"material_id": "photo", "tag_box_id": tag, "body_box_id": "body"}}}}
            bind_verified_attachment(sop, materials, bound)
            self.assertIs(bound["carrier"]["inputs"]["tag_connected"], expected)
        materials[0]["attachment_relation"]["relations"][0] = observed(verdict="detached", path_status="broken")
        bound = {"carrier": {"inputs": {"on_attached_tag": True, "tag_connected": True,
                  "attachment_ref": {"material_id": "photo", "tag_box_id": "tag", "body_box_id": "body"}}}}
        bind_verified_attachment(sop, materials, bound)
        self.assertIs(bound["carrier"]["inputs"]["tag_connected"], False)

    def test_no_cv_line_does_not_skip_multi_object_verification(self):
        boxes = [{**b, "void_mark_candidate": {"detected": False}} for b in BOXES]
        visual = {"ocr_lines": [], "occlusions": [], "label_boxes": boxes,
                  "page_void_candidate": {}, "attachments": [], "geometry_shapes": [],
                  "is_grayscale": False, "spatial_relations": [], "matrix_grid": None}
        ctx = {"compiled_rule": {"sop": {"checks": [{"cap_id": "cap.carrier_threshold"}]}},
               "materials": [{"material_id": "photo", "page_index": 1, "role": "package_photos",
                              "abs_path": "dummy.png", "media_type": "image/png"}],
               "metadata": {}, "audit_unit_id": "generic", "rule_key": "generic@1"}
        client = RecordingVision([observed(verdict="detached", path_status="broken")])
        with patch("runtime.perception.run_visual_toolbox", return_value=visual), patch(
                "runtime.perception.load_material_image", return_value=np.zeros((200, 300, 3), dtype=np.uint8)):
            graph, _ = extract_facts_for_task(ctx, vlm_client=client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(graph["materials"][0]["attachment_verified"], "detached")

    def test_cache_changes_with_runtime_or_model(self):
        with patch("runtime.provenance.runtime_source_sha256", return_value="old"):
            old = execution_provenance(SimpleNamespace(model="model-a"), None)
            changed_model = execution_provenance(SimpleNamespace(model="model-b"), None)
        with patch("runtime.provenance.runtime_source_sha256", return_value="new"):
            changed_code = execution_provenance(SimpleNamespace(model="model-a"), None)
        self.assertNotEqual(old["cache_namespace"], changed_model["cache_namespace"])
        self.assertNotEqual(old["cache_namespace"], changed_code["cache_namespace"])

    def test_visual_roles_cannot_be_overridden_by_global_text_model(self):
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "deepseek-v4-pro"}, clear=True), patch(
                "engine.model_config.load_dotenv", return_value={"DEEPSEEK_MODEL": "deepseek-v4-pro"}):
            for role in ("vlm", "annotate", "eval_vlm"):
                self.assertEqual(resolve_role_model(role), "deepseek-flash")
                self.assertEqual(resolve_role_model(role, {"model_and_tool_config": {"roles": {role: "visual-specific"}}}), "visual-specific")
            self.assertEqual(resolve_role_model("binder"), "deepseek-v4-pro")

    def test_explicit_nonvisual_model_fails_before_image_request(self):
        client = DeepSeekVisionClient(api_key="test", base_url="https://api.deepseek.com", model="deepseek-v4-pro")
        with patch.object(client, "_post") as post, self.assertRaises(PerceptionToolError) as caught:
            client.chat_vision_json("inspect", np.zeros((20, 20, 3), dtype=np.uint8))
        self.assertEqual(caught.exception.error_code, "ERR_VISION_MODEL_UNSUPPORTED")
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
