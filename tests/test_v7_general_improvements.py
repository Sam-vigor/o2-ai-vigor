"""Unit tests for v7 general capability, SOP executor & perception improvements (zero rule_id hardcoding)."""

from __future__ import annotations

import unittest

from engine.capabilities import resolve_capability
from engine.capabilities.carrier_spatial import check_spatial_geometry
from engine.capabilities.date_ops import check_withdrawal_boundary
from runtime.perception import compute_supplementary_view_anchors
from runtime.sop_executor import execute_rule_sop


class TestV7GeneralImprovements(unittest.TestCase):
    def test_withdrawal_boundary_without_start_date(self) -> None:
        res = check_withdrawal_boundary(
            review_date="2029-07-11",
            withdrawal_date="2029-07-12",
            issue_date="2029-01-01",
            start_date=None,
            end_date="2029-07-12",
        )
        self.assertEqual(res["status"], "pass")
        self.assertEqual(res["reason_code"], "withdrawal_boundary_ok")

    def test_same_label_box_missing_vs_unknown(self) -> None:
        res_missing = check_spatial_geometry(
            visual_facts={"label_box_ids": ["box_0", "MISSING"]},
            mode="same_label_box",
        )
        self.assertEqual(res_missing["status"], "reject")
        self.assertEqual(res_missing["reason_code"], "spatial_required_field_missing")

        res_unknown = check_spatial_geometry(
            visual_facts={"label_box_ids": ["box_0", None]},
            mode="same_label_box",
        )
        self.assertEqual(res_unknown["status"], "ambiguous")
        self.assertEqual(res_unknown["reason_code"], "spatial_label_box_unknown")

    def test_sop_executor_numeric_value_pair_aliases_and_step_refs(self) -> None:
        task_ctx = {
            "rule_key": "R_NUM@1.0",
            "artifact_sha256": "0" * 64,
            "review_date": "2026-06-01",
            "metadata": {},
            "compiled_rule": {
                "sop": {
                    "clarifications": [],
                    "checks": [
                        {
                            "step_id": "conv_front",
                            "phase": "compliance",
                            "cap_id": "cap.unit_convert",
                            "cap_version": "1.0.0",
                            "source_quote": "换算单位",
                            "args": {
                                "value": "$facts.v1",
                                "from_unit": "kg",
                                "to_unit": "g",
                                "allowed_conversions": {"kg->g": "1000"},
                            },
                        },
                        {
                            "step_id": "check_rel",
                            "phase": "compliance",
                            "cap_id": "cap.numeric_relation",
                            "cap_version": "1.0.0",
                            "source_quote": "相差不得超过较大值的 1%",
                            "args": {"operator": "relative_tolerance", "params": {"max_rel_diff": "0.01"}},
                        },
                    ],
                }
            },
        }
        fact_graph = {
            "bound_steps": {
                "conv_front": {"inputs": {"value": "0.75", "from_unit": "kg", "to_unit": "g", "allowed_conversions": {"kg->g": "1000"}}, "evidence_refs": []},
                "check_rel": {
                    "inputs": {
                        "operator": "relative_tolerance",
                        "values": {"value1": "$step.conv_front.result", "value2": "745"},
                        "params": {"tolerance": "0.01"},
                    },
                    "evidence_refs": [],
                },
            }
        }
        verdict = execute_rule_sop(task_ctx, fact_graph, resolve_capability)
        self.assertEqual(verdict["label"], "pass")

    def test_special_conflict_single_pair_map_short_circuits_cleanly(self) -> None:
        task_ctx = {
            "rule_key": "R_BASE@3.0",
            "artifact_sha256": "0" * 64,
            "review_date": "2029-07-12",
            "metadata": {"declared_model": "EDU-753"},
            "compiled_rule": {
                "sop": {
                    "clarifications": [],
                    "checks": [
                        {
                            "step_id": "conflict_cert",
                            "phase": "special_conflict",
                            "cap_id": "cap.cross_source_match",
                            "cap_version": "1.0.0",
                            "source_quote": "两份同号证明文件冲突",
                            "args": {"mode": "pair_map_exact"},
                        },
                        {
                            "step_id": "cross_match",
                            "phase": "compliance",
                            "cap_id": "cap.cross_source_match",
                            "cap_version": "1.0.0",
                            "source_quote": "编号一致",
                            "args": {"mode": "all_equal"},
                        },
                    ],
                }
            },
        }
        fact_graph = {
            "bound_steps": {
                "conflict_cert": {
                    "inputs": {
                        "mode": "pair_map_exact",
                        "sources": {"actual_pairs": {"QLAB-753827": "2029-01-01~2029-07-12"}, "declared_pairs": {}},
                    },
                    "evidence_refs": [],
                },
                "cross_match": {
                    "inputs": {"mode": "all_equal", "sources": {"values": ["QLAB-753826", "QLAB-753827"]}},
                    "evidence_refs": [],
                },
            }
        }
        verdict = execute_rule_sop(task_ctx, fact_graph, resolve_capability)
        self.assertEqual(verdict["label"], "reject")
        self.assertEqual(verdict["reason_code"], "cross_source_mismatch")

    def test_presence_only_model_norm_when_declared_not_required(self) -> None:
        task_ctx = {
            "rule_key": "R_BOX@3.0",
            "artifact_sha256": "0" * 64,
            "review_date": "2026-06-15",
            "metadata": {"package_longest_edge_mm": 35},
            "compiled_rule": {
                "sop": {
                    "clarifications": [],
                    "checks": [
                        {
                            "step_id": "check_outer",
                            "phase": "compliance",
                            "cap_id": "cap.model_norm",
                            "cap_version": "1.0.0",
                            "source_quote": "其他盒子须把型号放在外包装",
                            "args": {},
                        }
                    ],
                }
            },
        }
        fact_graph = {
            "bound_steps": {
                "check_outer": {
                    "inputs": {"actual": "EDU-753", "declared": None, "actual_unreadable": False},
                    "evidence_refs": [],
                }
            }
        }
        verdict = execute_rule_sop(task_ctx, fact_graph, resolve_capability)
        self.assertEqual(verdict["label"], "pass")
        self.assertEqual(verdict["reason_code"], "all_checks_passed")

    def test_compute_supplementary_view_anchors(self) -> None:
        base_occ = {
            "material_id": "m_occ",
            "is_voided": "not_voided",
            "parsed_fields": {
                "型号": [{"status": "occluded", "value": None}],
                "材料编号": [{"status": "readable", "value": "QLAB-753826"}],
            },
        }
        # 1. matched
        sup_match = {
            "material_id": "m_sup",
            "is_voided": "not_voided",
            "parsed_fields": {
                "型号": [{"status": "readable", "value": "EDU-753"}],
                "材料编号": [{"status": "readable", "value": "QLAB-753826"}],
            },
        }
        res_m = compute_supplementary_view_anchors([base_occ, sup_match], {"target_field": "型号"})
        self.assertEqual(res_m["anchor_status"], "matched")
        self.assertTrue(res_m["same_entity_confirmed"])

        # 2. mismatched
        sup_diff = {
            "material_id": "m_sup2",
            "is_voided": "not_voided",
            "parsed_fields": {
                "型号": [{"status": "readable", "value": "EDU-753"}],
                "材料编号": [{"status": "readable", "value": "QLAB-753827"}],
            },
        }
        res_d = compute_supplementary_view_anchors([base_occ, sup_diff], {"target_field": "型号"})
        self.assertEqual(res_d["anchor_status"], "mismatched")
        self.assertFalse(res_d["same_entity_confirmed"])

        # 3. unconfirmable (anchor occluded on supplement)
        sup_unconf = {
            "material_id": "m_sup3",
            "is_voided": "not_voided",
            "parsed_fields": {
                "型号": [{"status": "readable", "value": "EDU-753"}],
                "材料编号": [{"status": "occluded", "value": None}],
            },
        }
        res_u = compute_supplementary_view_anchors([base_occ, sup_unconf], {"target_field": "型号"})
        self.assertEqual(res_u["anchor_status"], "unconfirmable")
        self.assertIsNone(res_u["same_entity_confirmed"])

    def test_deep_merge_preserves_step_refs_and_scalar_all_equal_and_member_aliases(self) -> None:
        # 1. Bound values={"value1": None, "value2": None} must NOT overwrite $step.*.result
        task_ctx = {
            "rule_key": "R_CHAIN@1.0",
            "artifact_sha256": "0" * 64,
            "review_date": "2026-06-01",
            "metadata": {},
            "compiled_rule": {
                "sop": {
                    "clarifications": [],
                    "checks": [
                        {
                            "step_id": "conv",
                            "phase": "compliance",
                            "cap_id": "cap.unit_convert",
                            "cap_version": "1.0.0",
                            "source_quote": "换算",
                            "args": {
                                "value": "$facts.v",
                                "from_unit": "kg",
                                "to_unit": "g",
                                "allowed_conversions": {"kg->g": "1000"},
                            },
                        },
                        {
                            "step_id": "rel",
                            "phase": "compliance",
                            "cap_id": "cap.numeric_relation",
                            "cap_version": "1.0.0",
                            "source_quote": "1% 容差",
                            "args": {
                                "operator": "relative_tolerance",
                                "values": {"value1": "$step.conv.result", "value2": "750"},
                                "params": {"max_rel_diff": "0.01"},
                            },
                        },
                        {
                            "step_id": "cs_scalar",
                            "phase": "compliance",
                            "cap_id": "cap.cross_source_match",
                            "cap_version": "1.0.0",
                            "source_quote": "一致",
                            "args": {"mode": "all_equal"},
                        },
                        {
                            "step_id": "mem_alias",
                            "phase": "compliance",
                            "cap_id": "cap.cross_source_match",
                            "cap_version": "1.0.0",
                            "source_quote": "包含",
                            "args": {"mode": "member_in_list"},
                        },
                        {
                            "step_id": "occ_eval",
                            "phase": "compliance",
                            "cap_id": "cap.applicability_eval",
                            "cap_version": "1.0.0",
                            "source_quote": "遮挡补充",
                            "args": {
                                "expr": {
                                    "op": "OR",
                                    "children": [
                                        {"left": "main_view_field_occluded", "op": "EQ", "right": False},
                                        {"left": "supplementary_view_same_field", "op": "EQ", "right": True},
                                    ],
                                },
                                "metadata": "$facts.metadata",
                            },
                        },
                    ],
                }
            },
        }
        fact_graph = {
            "bound_steps": {
                "conv": {"inputs": {"value": 0.75, "from_unit": "kg", "to_unit": "g"}, "evidence_refs": []},
                "rel": {"inputs": {"values": {"value1": None, "value2": None}}, "evidence_refs": []},
                "cs_scalar": {
                    "inputs": {"mode": "all_equal", "sources": {"cert": "QLAB-123456", "pkg": "QLAB-123456"}},
                    "evidence_refs": [],
                },
                "mem_alias": {
                    "inputs": {"mode": "member_in_list", "sources": {"item": "EDU-1", "list": ["EDU-1", "EDU-2"]}},
                    "evidence_refs": [],
                },
                "occ_eval": {
                    "inputs": {
                        "metadata": {"main_view_field_occluded": True, "supplementary_view_same_field": False},
                    },
                    "is_unreadable": True,
                    "evidence_refs": [],
                },
            }
        }
        verdict = execute_rule_sop(task_ctx, fact_graph, resolve_capability)
        self.assertEqual(verdict["label"], "reject")
        self.assertEqual(verdict["reason_code"], "condition_not_satisfied")

    def test_clarification_gate_fallback_on_unknown_status(self) -> None:
        task_ctx = {
            "rule_key": "R_CLAR@3.0",
            "artifact_sha256": "0" * 64,
            "review_date": "2026-06-15",
            "metadata": {"package_longest_edge_mm": 35},
            "compiled_rule": {
                "sop": {
                    "clarifications": [
                        {
                            "clarification_id": "R060_undefined_smaller",
                            "reason_code": "rule_semantic_gap_clarification",
                            "message": "规则未定义较小尺寸分界",
                            "source_quotes": ["本规则未定义较小尺寸分界"],
                            "trigger_condition": {
                                "op": "NOT",
                                "child": {
                                    "op": "field_matches_declared",
                                    "field": "outer_package_model_text",
                                    "declared_field": "declared_model",
                                },
                            },
                        }
                    ],
                    "checks": [
                        {
                            "step_id": "check_outer",
                            "phase": "compliance",
                            "cap_id": "cap.model_norm",
                            "cap_version": "1.0.0",
                            "source_quote": "其他练习盒须把型号放在外包装",
                            "args": {},
                        }
                    ],
                }
            },
        }
        fg_trigger = {
            "clarification_facts": {"outer_package_model_text": None, "trigger_R060_undefined_smaller": True},
            "bound_steps": {"check_outer": {"inputs": {"actual": None, "declared": None}, "evidence_refs": []}},
        }
        v_trig = execute_rule_sop(task_ctx, fg_trigger, resolve_capability)
        self.assertEqual(v_trig["label"], "ambiguous")
        self.assertEqual(v_trig["reason_code"], "rule_semantic_gap_clarification")

        fg_no_trigger = {
            "clarification_facts": {"outer_package_model_text": "EDU-753", "trigger_R060_undefined_smaller": False},
            "bound_steps": {"check_outer": {"inputs": {"actual": "EDU-753", "declared": None}, "evidence_refs": []}},
        }
        v_ok = execute_rule_sop(task_ctx, fg_no_trigger, resolve_capability)
        self.assertEqual(v_ok["label"], "pass")


if __name__ == "__main__":
    unittest.main()
