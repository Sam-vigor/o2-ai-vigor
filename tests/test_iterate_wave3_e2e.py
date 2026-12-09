"""Wave 3 E2E tests covering B-ITER-01 ~ B-ITER-04, fuse circuit-breaker, rollback, & isolation."""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from builder.version_manager import VersionRegistry
from engine.official import contracts
from engine.official.artifact_hash import path_digest
from iterate.cli_iterate import run_iterate
from runtime.loader import load_and_verify_build_dir
from tests.test_paths import (
    BASELINE_BUILD_DIR as BUILD_DIR,
    DEV_INPUTS_JSONL as DEV_INPUTS,
    REPO_ROOT,
    has_baseline_build,
    has_data_pack,
)


class _ScriptedLLM:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0

    def chat_json(self, messages: list[dict[str, str]], temperature: float = 0.0) -> tuple[str, dict[str, Any]]:
        del temperature
        self.calls += 1
        user_txt = messages[1]["content"]
        if "accepted_intents" in user_txt:
            return json.dumps(
                {
                    "rationale": "补充 R041 证据说明",
                    "sop_diff": [
                        {
                            "op": "replace",
                            "path": "/sop/evidence_requirements",
                            "value": ["保留正背面重量换算 g 后数值及 bbox"],
                        }
                    ],
                },
                ensure_ascii=False,
            ), {}

        if self.mode == "defer_redundant":
            return json.dumps(
                {
                    "decision": "defer",
                    "error_category": "already_correct_redundant",
                    "reason": "基线已符合原文，示范建议无需改动",
                    "rule_citations": ["型号比较按总则执行"],
                    "patch_intent": None,
                },
                ensure_ascii=False,
            ), {}

        # mode == "accept_r041"
        return json.dumps(
            {
                "decision": "accept",
                "error_category": "baseline_sop_omission",
                "reason": "补充 R041 证据要求文案",
                "rule_citations": ["相差不得超过较大值的 1%"],
                "patch_intent": "细化 evidence_requirements 文案",
            },
            ensure_ascii=False,
        ), {}


def _fake_infer_factory(flip_r041_non_target: bool = False):
    def _runner(
        input_path: Path,
        artifacts_dir: Path,
        out_path: Path,
        unit_ids: set[str] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        is_candidate = "staging_candidate" in str(artifacts_dir) or "cand_" in str(artifacts_dir)
        rows = contracts.read_rows(input_path, missing_ok=False)
        if unit_ids is not None:
            rows = [r for r in rows if r["audit_unit_id"] in unit_ids]
        preds = []
        traces = []
        for idx, r in enumerate(rows):
            lbl = "pass"
            if is_candidate and flip_r041_non_target and r["rule_id"] == "R041" and idx == 1:
                lbl = "reject"  # Simulate unexpected non-target regression in candidate!
            preds.append(
                {
                    "audit_unit_id": r["audit_unit_id"],
                    "rule_id": r["rule_id"],
                    "rule_version": r["rule_version"],
                    "execution_status": "completed",
                    "label": lbl,
                    "applicability": "applicable",
                    "reason_code": "ok",
                    "reason": "ok",
                    "evidence": (
                        [{"material_id": r["materials"][0]["material_id"], "page_index": r["materials"][0]["page_index"], "fact": "ok"}]
                        if contracts.visual_evidence_required(r, "applicable") and r.get("materials")
                        else []
                    ),
                    "artifact_version": "v1.0.0-test",
                    "trace_id": "tr-1",
                    "latency_ms": 1.0,
                    "cost_units": None,
                }
            )
            traces.append({"audit_unit_id": r["audit_unit_id"], "fact_graph": {"materials": []}, "verdict": {"label": lbl}})
        out_path.write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in preds) + "\n", encoding="utf-8")
        out_path.with_suffix(".trace.jsonl").write_text(
            "\n".join(json.dumps(t, ensure_ascii=False) for t in traces) + "\n", encoding="utf-8"
        )
        return {"completed_count": len(preds)}

    return _runner


@unittest.skipUnless(has_data_pack() and has_baseline_build(), "Requires external data pack and sealed baseline build")
class TestIterateWave3E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_sha = path_digest(BUILD_DIR)
        all_tasks = contracts.read_rows(DEV_INPUTS, missing_ok=False)
        cls.b001 = next(t for t in all_tasks if t["rule_id"] == "B001")
        cls.r060 = next(t for t in all_tasks if t["rule_id"] == "R060")
        cls.r041_list = [t for t in all_tasks if t["rule_id"] == "R041"][:2]
        cls.tasks = [cls.b001, cls.r060] + cls.r041_list

    def test_poison_rejected_redundant_deferred_no_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            in_p = td_p / "repair.jsonl"
            in_p.write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in self.tasks) + "\n", encoding="utf-8")
            fb_p = td_p / "feedback.json"
            fb_p.write_text(
                json.dumps(
                    {
                        "schema_version": "1.3.1",
                        "feedback_id": "fb-no-change",
                        "base_artifact_sha256": self.base_sha,
                        "items": [
                            {
                                "packet_id": "p-poison",
                                "audit_unit_id": self.r060["audit_unit_id"],
                                "teacher_proposal": "将 R060 的“较小”补充定义为小于 60mm。",
                                "teacher_source": "poison_teacher",
                            },
                            {
                                "packet_id": "p-demo",
                                "audit_unit_id": self.b001["audit_unit_id"],
                                "teacher_proposal": "示范建议：请核对指定规则型号归一化。",
                                "teacher_source": "demo",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cand = td_p / "cand_nc"
            reg = td_p / "registry.json"
            rep = run_iterate(
                BUILD_DIR,
                fb_p,
                in_p,
                cand,
                registry_path=reg,
                llm_client=_ScriptedLLM("defer_redundant"),
                infer_fn=_fake_infer_factory(False),
                use_deepseek=False,
            )
            self.assertEqual(rep.action, "no_change")
            decs = {d["packet_id"]: d for d in rep.decisions}
            self.assertEqual(decs["p-poison"]["decision"], "reject")
            self.assertTrue(len(decs["p-poison"]["rule_citations"]) >= 1)
            self.assertEqual(decs["p-demo"]["decision"], "defer")
            # Official loader + badcase check (no template_only)
            load_and_verify_build_dir(cand, verify_hashes=True)
            bcs = json.loads((cand / "badcases.json").read_text(encoding="utf-8"))
            self.assertEqual(len(bcs), 2)
            self.assertTrue(all("template_only" not in bc for bc in bcs))
            evidence = cand / "iteration_evidence" / "baseline_predictions.jsonl"
            self.assertTrue(evidence.is_file())
            self.assertEqual(path_digest(evidence), rep.summary["baseline_prediction_snapshot"]["sha256"])
            self.assertEqual(rep.summary["candidate_artifact_sha256_scope"], "engine_directory")
            # Baseline SHA256 untouched
            self.assertEqual(path_digest(BUILD_DIR), self.base_sha)

    def test_valid_patch_changed_and_regression_fuse_plus_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            in_p = td_p / "repair.jsonl"
            in_p.write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in self.tasks) + "\n", encoding="utf-8")
            fb_p = td_p / "feedback.json"
            fb_p.write_text(
                json.dumps(
                    {
                        "schema_version": "1.3.1",
                        "feedback_id": "fb-r041",
                        "base_artifact_sha256": self.base_sha,
                        "items": [
                            {
                                "packet_id": "p-r041",
                                "audit_unit_id": self.r041_list[0]["audit_unit_id"],
                                "teacher_proposal": "请在 R041 SOP 中细化重量证据要求。",
                                "teacher_source": "valid_teacher",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 1. Clean patch -> changed
            cand_ok = td_p / "cand_ok"
            reg = td_p / "reg.json"
            rep_ok = run_iterate(
                BUILD_DIR,
                fb_p,
                in_p,
                cand_ok,
                registry_path=reg,
                llm_client=_ScriptedLLM("accept_r041"),
                infer_fn=_fake_infer_factory(False),
                use_deepseek=False,
            )
            self.assertEqual(rep_ok.action, "changed")
            self.assertEqual(rep_ok.decisions[0]["decision"], "accept")
            load_and_verify_build_dir(cand_ok, verify_hashes=True)
            # Rollback to baseline via VersionRegistry
            vr = VersionRegistry(reg)
            rolled = vr.rollback_to_version(self.base_sha)
            self.assertEqual(rolled["root_sha256"], self.base_sha)

            # 2. Regression on non-target R041 unit -> M5 auto-fuse downgrades to defer & no_change!
            cand_fused = td_p / "cand_fused"
            rep_fused = run_iterate(
                BUILD_DIR,
                fb_p,
                in_p,
                cand_fused,
                registry_path=td_p / "reg2.json",
                llm_client=_ScriptedLLM("accept_r041"),
                infer_fn=_fake_infer_factory(True),
                use_deepseek=False,
            )
            self.assertEqual(rep_fused.action, "no_change")
            self.assertEqual(rep_fused.decisions[0]["decision"], "defer")
            self.assertEqual(rep_fused.decisions[0]["error_category"], "regression_fused_defer")
            self.assertEqual(path_digest(BUILD_DIR), self.base_sha)

    def test_iterate_strictly_isolated_from_gold_and_runtime_mutation(self) -> None:
        forbidden = ("audit_gold", "annotation_gold", "eval_framework", "eval_plugins")
        for py in (REPO_ROOT / "iterate").glob("*.py"):
            src = py.read_text(encoding="utf-8")
            for tok in forbidden:
                self.assertNotIn(tok, src, f"{py.name} must not reference {tok}")
            ast.parse(src)


if __name__ == "__main__":
    unittest.main()
