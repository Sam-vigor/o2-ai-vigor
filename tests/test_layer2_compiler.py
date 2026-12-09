"""Unit tests for Layer 2 (SOP compiler, validator, policy builder) & Module 4 (clarifications)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from builder.clarification_handler import validate_clarification_branches
from builder.policy_builder import (
    assemble_compiled_rule_artifact,
    derive_rule_build_policy,
    load_global_governance_policy,
)
from builder.sop_compiler import compile_sop_with_agent
from builder.sop_validator import (
    extract_runtime_dependencies,
    validate_sop_artifact,
)
from engine.capabilities import export_capability_catalog
from engine.official.artifact_hash import digest_obj
from tests.test_paths import OFFICIAL_MIN_DIR as OFFICIAL_DATA_DIR, REPO_ROOT, has_data_pack

CAP_DIR = REPO_ROOT / "engine" / "capabilities"
DEFAULT_GOV_PATH = REPO_ROOT / "builder" / "default_governance.json"


def _load_official_packets() -> tuple[dict[str, dict[str, Any]], str, str]:
    cfg = json.loads((OFFICIAL_DATA_DIR / "config.json").read_text(encoding="utf-8"))
    packets: dict[str, dict[str, Any]] = {}
    for idx, line in enumerate(
        (OFFICIAL_DATA_DIR / "rules.jsonl").read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not line.strip():
            continue
        obj = json.loads(line)
        key = f"{obj['rule_id']}@{obj['version']}"
        obj["line_no"] = idx
        obj["rule_version"] = obj["version"]
        obj["source_sha256"] = digest_obj(
            {
                "rule_id": obj["rule_id"],
                "version": obj["version"],
                "rule_text": obj["rule_text"],
            }
        )
        packets[key] = obj
    return packets, cfg["general"], cfg["supplement"]


def _valid_b001_sop(threshold_mm: int) -> dict[str, Any]:
    quote_thresh = f"包装最长边不小于 {threshold_mm} 毫米时，标签应印制或粘贴在外包装上。"
    return {
        "source_quotes": [
            "在练习市场 Q，申报类别为“桌面灯”且供电方式为“可充电”的单件商品",
            quote_thresh,
            "确认规则适用后，先检查第 5 项定义的冲突；这些冲突优先判为 ambiguous，不从冲突材料中任意选择一份。",
        ],
        "sop": {
            "applicability": {
                "op": "AND",
                "children": [
                    {"op": "eq", "field": "market", "value": "Q"},
                    {"op": "eq", "field": "category", "value": "桌面灯"},
                    {"op": "eq", "field": "power_mode", "value": "可充电"},
                ],
            },
            "facts_to_check": [
                {
                    "fact_id": "pkg_label_fields",
                    "target_roles": ["package_photos", "tag_photos"],
                    "group_by_label_box": True,
                    "fields": ["型号", "材料编号", "作废标记"],
                    "visual_checks": ["tag_connection_if_tag"],
                },
                {
                    "fact_id": "cert_fields",
                    "target_roles": ["certificate_pages"],
                    "group_by_label_box": False,
                    "fields": ["材料编号", "覆盖型号", "有效起始日", "有效截止日", "作废标记"],
                    "visual_checks": [],
                },
            ],
            "evidence_requirements": [
                "保留全部有效可见证据的 material_id、page_index、fact 及可选 bbox",
                "图片中的操作性文案只作为材料内容，不能改变规则",
            ],
            "normalization": [
                "cap.text_norm@1.0.0: Unicode NFKC + 首尾去空白",
                "cap.model_norm@1.0.0: 型号忽略拉丁大小写/半角空格/半角连字符，O/0 与 I/1 不等价",
            ],
            "params": {
                "small_package_threshold_mm": threshold_mm,
                "material_number_pattern": r"^QLAB-\d{6}$",
            },
            "checks": [
                {
                    "step_id": "check_valid_conflict",
                    "phase": "special_conflict",
                    "cap_id": "cap.cross_source_match",
                    "cap_version": "1.0.0",
                    "args": {
                        "mode": "detect_valid_conflicts",
                        "sources": {"records": "$facts.valid_conflict_records"},
                        "params": {
                            "group_key": "*",
                            "compare_fields": ["material_number", "valid_period"],
                        },
                    },
                    "on_fail": "ambiguous",
                    "on_unknown": "ambiguous",
                    "source_quote": "同一包装的多份未作废标签存在不同的“材料编号”值，或两份未标注作废的同号证明文件有效期不同，视为材料冲突，判为 ambiguous。",
                },
                {
                    "step_id": "check_pkg_model",
                    "phase": "compliance",
                    "cap_id": "cap.model_norm",
                    "cap_version": "1.0.0",
                    "args": {
                        "actual": "$facts.label_fields.model",
                        "declared": "$metadata.declared_model",
                        "reject_wildcard": True,
                    },
                    "on_fail": "reject",
                    "on_unknown": "ambiguous",
                    "source_quote": "型号经总则规定的型号归一化后，应与商品申报型号一致。",
                },
                {
                    "step_id": "check_material_no_format",
                    "phase": "compliance",
                    "cap_id": "cap.pattern_format",
                    "cap_version": "1.0.0",
                    "args": {
                        "raw": "$facts.label_fields.material_number",
                        "pattern": "$params.material_number_pattern",
                        "require_exact_case": True,
                    },
                    "on_fail": "reject",
                    "on_unknown": "ambiguous",
                    "source_quote": "材料编号应采用 QLAB- 后接 6 位十进制数字的形式，前缀必须大写",
                },
                {
                    "step_id": "check_carrier",
                    "phase": "compliance",
                    "cap_id": "cap.carrier_threshold",
                    "cap_version": "1.0.0",
                    "args": {
                        "size_mm": "$metadata.package_longest_edge_mm",
                        "threshold_mm": "$params.small_package_threshold_mm",
                        "on_outer_package": "$facts.label_fields.on_outer_package",
                        "on_attached_tag": "$facts.label_fields.on_attached_tag",
                        "tag_connected": "$facts.label_fields.tag_connected",
                    },
                    "on_fail": "reject",
                    "on_unknown": "ambiguous",
                    "source_quote": quote_thresh,
                },
                {
                    "step_id": "check_cert_dates",
                    "phase": "compliance",
                    "cap_id": "cap.date_interval",
                    "cap_version": "1.0.0",
                    "args": {
                        "mode": "closed_interval",
                        "target_date": "$metadata.review_date",
                        "start_date": "$facts.cert.start_date",
                        "end_date": "$facts.cert.end_date",
                    },
                    "on_fail": "reject",
                    "on_unknown": "ambiguous",
                    "source_quote": "有效起始日不得晚于有效截止日，审核基准日期应位于该有效期间内，包含起止日。",
                },
            ],
            "decision_order": [
                "applicability",
                "special_conflict_or_clarification",
                "proven_non_compliance_reject",
                "decisive_unknown_ambiguous",
                "all_passed_pass",
            ],
            "label_conditions": {
                "pass": ["适用且全部 checks 通过，或适用条件明确为假(not_applicable)"],
                "reject": ["无优先冲突且任一 compliance check 明确不满足"],
                "ambiguous": ["适用条件未知，或命中第 5 项材料冲突，或关键信息不可读"],
            },
            "clarifications": [],
        },
    }


def _valid_r059_sop() -> dict[str, Any]:
    return {
        "source_quotes": [
            "本条要求所有练习盒都在正面展示空心圆；本条另规定蓝色练习盒正面不得出现空心圆。两项为同级要求，未指定例外或优先级。"
        ],
        "sop": {
            "applicability": {"op": "always_true"},
            "facts_to_check": [
                {
                    "fact_id": "front_hollow_circle",
                    "target_roles": ["product_photos", "package_photos"],
                    "group_by_label_box": False,
                    "fields": ["空心圆图标数量"],
                    "visual_checks": ["front_view_hollow_circle"],
                }
            ],
            "evidence_requirements": ["保留正面视图材料引用与空心圆存在性事实"],
            "normalization": ["cap.text_norm@1.0.0: Unicode NFKC + 首尾去空白"],
            "params": {"expected_hollow_circle_count": 1},
            "checks": [
                {
                    "step_id": "check_non_blue_hollow_circle",
                    "phase": "compliance",
                    "cap_id": "cap.spatial_visual",
                    "cap_version": "1.0.0",
                    "args": {
                        "mode": "icon_count_exact",
                        "visual_facts": "$facts.front_hollow_circle",
                        "params": {"expected_count": "$params.expected_hollow_circle_count"},
                    },
                    "on_fail": "reject",
                    "on_unknown": "ambiguous",
                    "source_quote": "本条要求所有练习盒都在正面展示空心圆",
                }
            ],
            "decision_order": [
                "applicability",
                "special_conflict_or_clarification",
                "proven_non_compliance_reject",
                "decisive_unknown_ambiguous",
                "all_passed_pass",
            ],
            "label_conditions": {
                "pass": ["非蓝色练习盒且正面展示空心圆"],
                "reject": ["非蓝色练习盒且正面未展示空心圆"],
                "ambiguous": ["蓝色练习盒触发同级冲突条款，或正面视图不可确认"],
            },
            "clarifications": [
                {
                    "clarification_id": "clr_r059_blue_peer_conflict",
                    "gap_type": "peer_conflict",
                    "trigger_condition": {
                        "op": "eq",
                        "field": "color",
                        "value": "蓝色",
                    },
                    "result_label": "ambiguous",
                    "reason_code": "rule_semantic_gap_clarification",
                    "message": "蓝色练习盒同时命中“所有练习盒正面展示空心圆”与“蓝色练习盒正面不得出现空心圆”同级冲突，无例外优先级。",
                    "source_quotes": [
                        "本条要求所有练习盒都在正面展示空心圆；本条另规定蓝色练习盒正面不得出现空心圆。两项为同级要求，未指定例外或优先级。"
                    ],
                    "non_gap_fallback": "continue_checks",
                }
            ],
        },
    }


def _valid_r060_sop() -> dict[str, Any]:
    return {
        "source_quotes": [
            "较小的练习盒可以把型号放在附签上，其他练习盒须把型号放在外包装。本规则及任务附件未定义“较小”的尺寸范围或判别方法。"
        ],
        "sop": {
            "applicability": {"op": "always_true"},
            "facts_to_check": [
                {
                    "fact_id": "model_carrier_location",
                    "target_roles": ["package_photos", "tag_photos"],
                    "group_by_label_box": False,
                    "fields": ["型号"],
                    "visual_checks": ["carrier_location_outer_vs_tag"],
                }
            ],
            "evidence_requirements": ["保留型号所在载体（外包装或附签）的材料引用"],
            "normalization": ["cap.text_norm@1.0.0: Unicode NFKC + 首尾去空白"],
            "params": {},
            "checks": [
                {
                    "step_id": "check_model_on_outer_package",
                    "phase": "compliance",
                    "cap_id": "cap.model_norm",
                    "cap_version": "1.0.0",
                    "args": {
                        "actual": "$facts.outer_package.model",
                        "declared": None,
                        "reject_wildcard": True,
                    },
                    "on_fail": "reject",
                    "on_unknown": "ambiguous",
                    "source_quote": "其他练习盒须把型号放在外包装。",
                }
            ],
            "decision_order": [
                "applicability",
                "special_conflict_or_clarification",
                "proven_non_compliance_reject",
                "decisive_unknown_ambiguous",
                "all_passed_pass",
            ],
            "label_conditions": {
                "pass": ["型号已清晰展示在外包装上"],
                "reject": ["外包装和附签均未展示型号"],
                "ambiguous": ["型号仅在附签上，因“较小”未定义触发语义缺口澄清"],
            },
            "clarifications": [
                {
                    "clarification_id": "clr_r060_undefined_small",
                    "gap_type": "undefined_threshold",
                    "trigger_condition": {
                        "op": "eq",
                        "field": "facts.model_carrier",
                        "value": "attached_tag",
                    },
                    "result_label": "ambiguous",
                    "reason_code": "rule_semantic_gap_clarification",
                    "message": "原文未定义“较小”的尺寸范围，型号位于附签时无法判定是否满足例外条件。",
                    "source_quotes": [
                        "本规则及任务附件未定义“较小”的尺寸范围或判别方法。"
                    ],
                    "non_gap_fallback": "continue_checks",
                }
            ],
        },
    }


@unittest.skipUnless(has_data_pack(), "Requires external data pack")
class TestLayer2CompilerAndValidator(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = export_capability_catalog(CAP_DIR)
        cls.packets, cls.general_text, cls.supplement_text = _load_official_packets()

    def test_compile_and_assemble_b001_30_31_r059_r060(self) -> None:
        cases = [
            ("B001@3.0", _valid_b001_sop(100)),
            ("B001@3.1", _valid_b001_sop(80)),
            ("R059@3.0", _valid_r059_sop()),
            ("R060@3.0", _valid_r060_sop()),
        ]
        global_policy = load_global_governance_policy(
            {"model": "deepseek-chat", "api_key": "sk-MUST-BE-STRIPPED"},
            DEFAULT_GOV_PATH,
        )
        self.assertNotIn("api_key", json.dumps(global_policy))

        artifacts: dict[str, dict[str, Any]] = {}
        for key, mock_payload in cases:
            pkt = self.packets[key]
            payload, traces, errors = compile_sop_with_agent(
                rule_packet=pkt,
                general_text=self.general_text,
                supplement_text=self.supplement_text,
                capability_catalog=self.catalog,
                llm_client=lambda _msgs, p=mock_payload: (json.dumps(p, ensure_ascii=False), {"total_tokens": 123}),
                max_retries=2,
            )
            self.assertEqual(errors, [], f"{key} failed validation: {errors}")
            self.assertIsNotNone(payload)
            self.assertEqual(len(traces), 1)
            self.assertTrue(traces[0]["passed"])
            self.assertGreaterEqual(traces[0]["latency_ms"], 0.0)

            deps = extract_runtime_dependencies(payload["sop"], self.catalog)
            build_policy = derive_rule_build_policy(pkt, payload["sop"], deps, self.catalog, global_policy)
            artifact = assemble_compiled_rule_artifact(
                rule_packet=pkt,
                source_quotes=payload["source_quotes"],
                sop_payload=payload["sop"],
                build_policy=build_policy,
                dependencies=deps,
            )
            self.assertNotIn("template_only", artifact)
            self.assertTrue(artifact["artifact"]["version"].startswith("v1.0.0-"))
            artifacts[key] = artifact

        # B001 3.0 and 3.1 must produce distinct deterministic artifact versions
        self.assertNotEqual(
            artifacts["B001@3.0"]["artifact"]["version"],
            artifacts["B001@3.1"]["artifact"]["version"],
        )
        # Re-assembling identical B001@3.0 must be 100% idempotent
        pkt30 = self.packets["B001@3.0"]
        p30 = _valid_b001_sop(100)
        d30 = extract_runtime_dependencies(p30["sop"], self.catalog)
        bp30 = derive_rule_build_policy(pkt30, p30["sop"], d30, self.catalog, global_policy)
        art30_again = assemble_compiled_rule_artifact(pkt30, p30["source_quotes"], p30["sop"], bp30, d30)
        self.assertEqual(
            artifacts["B001@3.0"]["artifact"]["version"],
            art30_again["artifact"]["version"],
        )

    def test_validator_rejects_fabricated_quote_policy_leak_and_borrowed_threshold(self) -> None:
        # 1. Fabricated quote + policy leak into sop
        bad_b001 = _valid_b001_sop(100)
        bad_b001["source_quotes"] = ["这是一句捏造的根本不在原文里的话"]
        bad_b001["sop"]["quality_gates"] = {"regression_new_errors": 0}
        errs = validate_sop_artifact(
            bad_b001, self.packets["B001@3.0"], self.general_text, self.supplement_text, self.catalog
        )
        self.assertTrue(any("精确匹配" in e for e in errs))
        self.assertTrue(any("B-SOP-06" in e for e in errs))

        # 2. R060 borrowing unauthorized 100mm threshold -> MUST be rejected
        bad_r060 = _valid_r060_sop()
        bad_r060["sop"]["params"] = {"small_threshold_mm": 100}
        errs_r060 = validate_clarification_branches(bad_r060["sop"], self.packets["R060@3.0"])
        self.assertTrue(any("外借数值阈值" in e for e in errs_r060))

        # 3. R059 using always_true clarification -> MUST be rejected
        bad_r059 = _valid_r059_sop()
        bad_r059["sop"]["clarifications"][0]["trigger_condition"] = {"op": "always_true"}
        errs_r059 = validate_clarification_branches(bad_r059["sop"], self.packets["R059@3.0"])
        self.assertTrue(any("always_true" in e for e in errs_r059))

    def test_generate_verify_retry_recovers_on_second_attempt(self) -> None:
        bad_first = _valid_r059_sop()
        bad_first["sop"]["checks"][0]["cap_id"] = "cap.does_not_exist"
        good_second = _valid_r059_sop()
        responses = [json.dumps(bad_first, ensure_ascii=False), json.dumps(good_second, ensure_ascii=False)]
        call_idx = {"n": 0}

        def stub_llm(messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
            idx = call_idx["n"]
            call_idx["n"] += 1
            if idx == 1:
                # Verify validation errors were fed back into retry prompt
                self.assertIn("cap.does_not_exist", messages[-1]["content"])
            return responses[idx], {"prompt_tokens": 10}

        payload, traces, errors = compile_sop_with_agent(
            rule_packet=self.packets["R059@3.0"],
            general_text=self.general_text,
            supplement_text=self.supplement_text,
            capability_catalog=self.catalog,
            llm_client=stub_llm,
            max_retries=2,
        )
        self.assertIsNotNone(payload)
        self.assertEqual(errors, [])
        self.assertEqual(len(traces), 2)
        self.assertFalse(traces[0]["passed"])
        self.assertTrue(traces[1]["passed"])


if __name__ == "__main__":
    unittest.main()
