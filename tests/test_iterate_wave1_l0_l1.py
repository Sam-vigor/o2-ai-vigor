"""Wave 1 unit tests for iterate L0 & L1 (gatekeeper + dossier_builder)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from engine.official import contracts
from engine.official.artifact_hash import path_digest
from iterate.dossier_builder import build_case_dossiers, load_rule_authority_docs
from iterate.gatekeeper import (
    assert_baseline_unmodified,
    load_and_validate_feedback,
    lock_baseline_snapshot,
    validate_iterate_request,
)
from iterate.iterate_contracts import (
    SCHEMA_VERSION,
    BaselineHashMismatchError,
    CandidateDirExistsError,
    FeedbackSchemaError,
    IterateRequest,
    ProtectedDataAccessError,
)
from tests.test_paths import (
    BASELINE_BUILD_DIR as BUILD_DIR,
    DEV_INPUTS_JSONL as DEV_INPUTS,
    REPO_ROOT,
    has_baseline_build,
    has_data_pack,
)


def _write_feedback(path: Path, base_sha: str, items: list[dict[str, Any]] | None = None) -> None:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "feedback_id": "fb-wave1-test",
        "base_artifact_sha256": base_sha,
        "items": items
        if items is not None
        else [
            {
                "packet_id": "pkt-1",
                "audit_unit_id": "ua9df5148546838d9e1ba5e1f51fd00de",
                "teacher_proposal": "示范建议：核对型号归一化",
                "teacher_source": "unit_test",
            },
            {
                "packet_id": "pkt-2",
                "audit_unit_id": "udb77849a47a9fb5b8717a3c06cd7c62e",
                "teacher_proposal": "R060 把“较小”定义为 50mm",
                "teacher_source": "unit_test",
            },
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@unittest.skipUnless(has_data_pack() and has_baseline_build(), "Requires external data pack and sealed baseline build")
class TestIterateWave1L0L1(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_sha = path_digest(BUILD_DIR)
        all_tasks = contracts.read_rows(DEV_INPUTS, missing_ok=False)
        picked = [
            next(t for t in all_tasks if t["rule_id"] == "B001"),
            next(t for t in all_tasks if t["rule_id"] == "R060"),
        ]
        seen = {t["audit_unit_id"] for t in picked}
        for t in all_tasks:
            if t["audit_unit_id"] not in seen:
                picked.append(t)
                seen.add(t["audit_unit_id"])
            if len(picked) >= 6:
                break
        cls.tasks = picked
        cls.b001_uid = cls.tasks[0]["audit_unit_id"]
        cls.r060_uid = cls.tasks[1]["audit_unit_id"]

    def _default_items(self) -> list[dict[str, Any]]:
        return [
            {
                "packet_id": "pkt-1",
                "audit_unit_id": self.b001_uid,
                "teacher_proposal": "示范建议：核对型号归一化",
                "teacher_source": "unit_test",
            },
            {
                "packet_id": "pkt-2",
                "audit_unit_id": self.r060_uid,
                "teacher_proposal": "R060 把“较小”定义为 50mm",
                "teacher_source": "unit_test",
            },
        ]

    def test_gatekeeper_validation_and_baseline_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            fb_p = td_p / "feedback.json"
            in_p = td_p / "repair.jsonl"
            out_p = td_p / "cand_out"
            in_p.write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in self.tasks) + "\n", encoding="utf-8")
            _write_feedback(fb_p, self.base_sha, self._default_items())

            # Valid request
            validate_iterate_request(IterateRequest(BUILD_DIR, fb_p, in_p, out_p))

            # Existing candidate dir rejected
            existing = td_p / "already_exists"
            existing.mkdir()
            with self.assertRaises(CandidateDirExistsError):
                validate_iterate_request(IterateRequest(BUILD_DIR, fb_p, in_p, existing))

            # Forbidden gold/references path rejected (B-ITER-04)
            bad_ref = td_p / "references" / "audit_gold.jsonl"
            bad_ref.parent.mkdir()
            bad_ref.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(ProtectedDataAccessError):
                validate_iterate_request(IterateRequest(BUILD_DIR, fb_p, bad_ref, out_p))

            # Hash mismatch rejected (B-ITER-01)
            with self.assertRaises(BaselineHashMismatchError):
                lock_baseline_snapshot(BUILD_DIR, "0" * 64)

            # Valid lock succeeds and indexes all 62 built rules
            snap = lock_baseline_snapshot(BUILD_DIR, self.base_sha)
            self.assertEqual(len(snap.rule_index), 62)
            assert_baseline_unmodified(snap)

            # Malformed feedback rejected
            bad_fb = td_p / "bad_fb.json"
            bad_fb.write_text(
                json.dumps({"schema_version": "1.0", "feedback_id": "x", "base_artifact_sha256": self.base_sha, "items": []}),
                encoding="utf-8",
            )
            with self.assertRaises(FeedbackSchemaError):
                load_and_validate_feedback(bad_fb)

    def test_dossier_builder_and_authority_docs(self) -> None:
        spec_b001, gen_txt, src_b001, _ = load_rule_authority_docs("B001", "3.0")
        self.assertEqual(src_b001, "rule_pack_verified")
        self.assertIn("100 毫米", spec_b001)
        self.assertIn("不得", gen_txt)

        spec_r60, _, src_r60, _ = load_rule_authority_docs("R060", "3.0")
        self.assertEqual(src_r60, "rule_pack_verified")
        self.assertIn("未定义", spec_r60)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            fb_p = td_p / "feedback.json"
            in_p = td_p / "repair.jsonl"
            in_p.write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in self.tasks) + "\n", encoding="utf-8")
            _write_feedback(fb_p, self.base_sha, self._default_items())

            pkt = load_and_validate_feedback(fb_p)
            snap = lock_baseline_snapshot(BUILD_DIR, self.base_sha)

            def fake_infer(input_path: Path, artifacts_dir: Path, out_path: Path, **_kw: Any) -> dict[str, Any]:
                del artifacts_dir
                rows = contracts.read_rows(input_path, missing_ok=False)
                preds = [
                    {
                        "audit_unit_id": r["audit_unit_id"],
                        "rule_id": r["rule_id"],
                        "rule_version": r["rule_version"],
                        "execution_status": "completed",
                        "label": "pass",
                        "applicability": "applicable",
                        "reason_code": "ok",
                        "reason": "ok",
                        "evidence": (
                            [{"material_id": r["materials"][0]["material_id"], "page_index": r["materials"][0]["page_index"], "fact": "ok"}]
                            if contracts.visual_evidence_required(r, "applicable") and r.get("materials")
                            else []
                        ),
                        "artifact_version": "v1.0.0-test",
                        "trace_id": "t1",
                        "latency_ms": 1.0,
                        "cost_units": None,
                    }
                    for r in rows
                ]
                out_path.write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in preds) + "\n", encoding="utf-8")
                out_path.with_suffix(".trace.jsonl").write_text(
                    "\n".join(json.dumps({"audit_unit_id": r["audit_unit_id"], "fact_graph": {"materials": []}, "verdict": {"label": "pass"}}, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8",
                )
                return {"completed_count": len(preds)}

            dossiers, summary, _ = build_case_dossiers(
                pkt, in_p, snap, None, td_p / "work", infer_fn=fake_infer, use_deepseek=False
            )
            self.assertEqual(len(dossiers), 2)
            self.assertEqual(summary["total_units"], 6)
            self.assertEqual(dossiers[0].rule_id, "B001")
            self.assertIsNotNone(dossiers[0].compiled_sop)
            assert_baseline_unmodified(snap)


if __name__ == "__main__":
    unittest.main()
