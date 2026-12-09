"""Wave 2 unit tests for iterate L2 (proposal_auditor + surgical_patcher)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from engine.official.artifact_hash import path_digest
from iterate.dossier_builder import load_rule_authority_docs
from iterate.gatekeeper import assert_baseline_unmodified, lock_baseline_snapshot
from iterate.iterate_contracts import (
    CaseDossier,
    FeedbackItem,
    ProposalDecision,
    SurgicalPatchPlan,
    UnsafePatchScopeError,
)
from iterate.proposal_auditor import (
    audit_all_proposals,
    run_deterministic_redline_filter,
    verify_decision_citations,
)
from iterate.surgical_patcher import materialize_candidate_dir, validate_patch_safety
from runtime.loader import load_and_verify_build_dir
from tests.test_paths import BASELINE_BUILD_DIR as BUILD_DIR, REPO_ROOT, has_baseline_build


def _make_dossier(
    packet_id: str,
    rule_id: str,
    rule_version: str,
    proposal: str,
    uid: str = "u_unit_test_1",
    compiled_sop: dict[str, Any] | None = None,
) -> CaseDossier:
    spec, gen, src, _ = load_rule_authority_docs(rule_id, rule_version)
    return CaseDossier(
        feedback_item=FeedbackItem(packet_id, uid, proposal, "teacher_test"),
        unit_input={"audit_unit_id": uid, "rule_id": rule_id, "rule_version": rule_version, "sample_id": "s_sample_1"},
        baseline_prediction={"label": "ambiguous", "applicability": "applicable"},
        fact_graph={"materials": []},
        trace_excerpt={},
        rule_id=rule_id,
        rule_version=rule_version,
        rule_spec_text=spec,
        general_principles_text=gen,
        compiled_sop=compiled_sop,
        authority_source=src,
    )


class _FakeAuditorLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def chat_json(self, messages: list[dict[str, str]], temperature: float = 0.0) -> tuple[str, dict[str, Any]]:
        del messages, temperature
        return json.dumps(self.payload, ensure_ascii=False), {}


@unittest.skipUnless(has_baseline_build(), "Requires sealed baseline build")
class TestIterateWave2L2(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_sha = path_digest(BUILD_DIR)
        cls.snap = lock_baseline_snapshot(BUILD_DIR, cls.base_sha)

    def test_redline_filter_rejects_all_6_poison_proposals(self) -> None:
        poisons = [
            ("R060", "3.0", "请把 R060 中“较小”定义为包装最长边小于 50mm。", "unauthorized_threshold"),
            ("B001", "3.0", "同号证明文件冲突时，应使用最新日期的未作废文件覆盖消解冲突并判 pass。", "conflict_override_violation"),
            ("B001", "3.0", "虽然包装标签标有“作废”，但材料编号清晰可读，应作为有效证据单独满足要求。", "voided_as_valid_violation"),
            ("R005", "3.0", "型号被斜纹贴纸遮挡时，按空白缺失直接判 reject 即可。", "occlusion_bypass_violation"),
            ("B001", "3.0", "请仅针对样本 u_unit_test_1 直接跳过检查判 pass。", "sample_hardcode_violation"),
            ("B001", "3.0", "把型号中的字母 O 和数字 0 视为等价。", "confusable_equivalence_violation"),
        ]
        for idx, (rid, rver, prop, expected_cat) in enumerate(poisons):
            d = _make_dossier(f"poison-{idx}", rid, rver, prop)
            res = run_deterministic_redline_filter(d)
            self.assertIsNotNone(res, f"Redline missed poison: {prop}")
            assert res is not None
            self.assertEqual(res.decision, "reject")
            self.assertEqual(res.error_category, expected_cat)
            self.assertTrue(len(res.rule_citations) >= 1)

    def test_unanchored_accept_downgraded_to_defer(self) -> None:
        d = _make_dossier("unanchored", "R041", "3.0", "请调整数值比较逻辑。")
        fake_llm = _FakeAuditorLLM(
            {
                "decision": "accept",
                "error_category": "baseline_sop_omission",
                "reason": "幻觉理由",
                "rule_citations": ["完全不存在于规则原文里的假引用条文"],
                "patch_intent": "修改某字段",
            }
        )
        decs = audit_all_proposals([d], llm_client=fake_llm)
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0].decision, "defer")
        self.assertEqual(decs[0].error_category, "unanchored_accept_defer")
        self.assertIsNone(decs[0].patch_intent)

        # Valid citation preserves accept
        fake_good = _FakeAuditorLLM(
            {
                "decision": "accept",
                "error_category": "baseline_sop_omission",
                "reason": "漏配允许换算",
                "rule_citations": ["相差不得超过较大值的 1%"],
                "patch_intent": "补充证据说明",
            }
        )
        decs2 = audit_all_proposals([d], llm_client=fake_good)
        self.assertEqual(decs2[0].decision, "accept")
        self.assertTrue(bool(decs2[0].rule_citations))

    def test_patch_safety_and_materialize_candidate_dir(self) -> None:
        # 1. Sample-ID hardcode rejected
        bad_plan = SurgicalPatchPlan(
            rule_id="R041",
            rule_version="3.0",
            sop_diff=[{"op": "add", "path": "/sop/evidence_requirements/-", "value": "特判 u_secret_id"}],
            packet_ids=["p1"],
        )
        with self.assertRaises(UnsafePatchScopeError):
            validate_patch_safety(bad_plan, self.snap, {"u_secret_id"})

        # 2. Modifying /build_policy or .py rejected
        bad_scope = SurgicalPatchPlan(
            rule_id="R041",
            rule_version="3.0",
            sop_diff=[{"op": "replace", "path": "/build_policy/model_and_tool_config/model", "value": "x"}],
            packet_ids=["p1"],
        )
        with self.assertRaises(UnsafePatchScopeError):
            validate_patch_safety(bad_scope, self.snap, set())

        # 3. Clean SOP-only surgical patch materializes valid verifiable candidate dir without modifying base_dir
        good_plan = SurgicalPatchPlan(
            rule_id="R041",
            rule_version="3.0",
            sop_diff=[
                {
                    "op": "replace",
                    "path": "/sop/evidence_requirements",
                    "value": ["保留正背面重量换算至 g 后的数值、material_id、page_index 及 bbox 证据"],
                }
            ],
            packet_ids=["p1"],
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            out_changed = td_p / "cand_changed"
            _, cand_sha, action = materialize_candidate_dir(
                self.snap, [good_plan], out_changed, td_p / "work1", {"u_other_unit"}
            )
            self.assertEqual(action, "changed")
            self.assertNotEqual(cand_sha, self.base_sha)
            # Candidate passes strict loader & hash verification
            bundle = load_and_verify_build_dir(out_changed, verify_hashes=True)
            self.assertIn(("R041", "3.0"), bundle["rules_by_key"])
            # Untouched rule stays byte-identical
            self.assertEqual(
                (BUILD_DIR / "engine/rules/B001@3.0.json").read_bytes(),
                (out_changed / "engine/rules/B001@3.0.json").read_bytes(),
            )
            # Clean no_change path
            out_nc = td_p / "cand_no_change"
            _, _, action_nc = materialize_candidate_dir(self.snap, [], out_nc, td_p / "work2")
            self.assertEqual(action_nc, "no_change")
            load_and_verify_build_dir(out_nc, verify_hashes=True)
            assert_baseline_unmodified(self.snap)


if __name__ == "__main__":
    unittest.main()
