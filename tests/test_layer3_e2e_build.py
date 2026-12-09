"""End-to-end acceptance tests for Phase 3 (Modules 5 & 6 + full 62-rule build CLI).

Covers all 5 acceptance scenarios from docs/build.md Section 8:
1. Clean 62-rule rebuild + official artifact_hash.py verification + 60-row CSV ledger
2. Corrupt/duplicate rule line injection with 1-based line_no isolation
3. Mid-build crash simulation + resume without rebuilding completed rules + idempotent retry + persistence
4. Transitive impact analysis & selective rebuild on rule change and capability change (unchanged hash preserved)
5. Release registration, activation, tamper rejection, and rollback to historical release
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from builder.cli_build import run_build_cli
from builder.job_store import BuildJobStore
from builder.packager import LEDGER_60_COLUMNS
from builder.version_manager import VersionRegistry
from engine.official.artifact_hash import path_digest
from tests.test_paths import OFFICIAL_MIN_DIR as OFFICIAL_DIR, REPO_ROOT, has_data_pack

CAP_DIR = REPO_ROOT / "engine" / "capabilities"


def _make_deterministic_compiler_stub(call_log: list[str] | None = None, fail_after: int | None = None):
    """Deterministic stub LLM returning strictly valid SOP JSON for any of the 62 official rules."""
    counter = {"n": 0}

    def _stub(messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
        user_content = messages[1]["content"]
        marker = "## 待编译规则（RuleInputPacket）\n"
        start = user_content.index(marker) + len(marker)
        end = user_content.index("\n\n请严格按照系统提示词", start)
        pkt = json.loads(user_content[start:end])

        rid = pkt["rule_id"]
        rver = pkt["rule_version"]
        rtext = pkt["rule_text"]
        rkey = f"{rid}@{rver}"

        counter["n"] += 1
        if fail_after is not None and counter["n"] > fail_after:
            raise RuntimeError(f"Simulated crash on {rkey}")
        if call_log is not None:
            call_log.append(rkey)

        quote = rtext.splitlines()[0][:60].strip()

        if rid == "B001":
            threshold = 80 if rver == "3.1" else 100
            payload = {
                "source_quotes": [
                    quote,
                    f"包装最长边不小于 {threshold} 毫米时",
                    "确认规则适用后，先检查第 5 项定义的冲突",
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
                            "fact_id": "pkg_fields",
                            "target_roles": ["package_photos", "tag_photos"],
                            "group_by_label_box": True,
                            "fields": ["型号", "材料编号"],
                            "visual_checks": ["tag_connection_if_tag"],
                        }
                    ],
                    "evidence_requirements": ["保留所有有效可见证据的 material_id、page_index、fact"],
                    "normalization": ["cap.text_norm@1.0.0", "cap.model_norm@1.0.0"],
                    "params": {
                        "small_package_threshold_mm": threshold,
                        "material_number_pattern": r"^QLAB-\d{6}$",
                    },
                    "checks": [
                        {
                            "step_id": "check_conflict",
                            "phase": "special_conflict",
                            "cap_id": "cap.cross_source_match",
                            "cap_version": "1.0.0",
                            "args": {
                                "mode": "detect_valid_conflicts",
                                "sources": {"records": "$facts.valid_conflict_records"},
                                "params": {"group_key": "*", "compare_fields": ["material_number"]},
                            },
                            "on_fail": "ambiguous",
                            "source_quote": "确认规则适用后，先检查第 5 项定义的冲突",
                        },
                        {
                            "step_id": "check_model",
                            "phase": "compliance",
                            "cap_id": "cap.model_norm",
                            "cap_version": "1.0.0",
                            "args": {
                                "actual": "$facts.label_fields.model",
                                "declared": "$metadata.declared_model",
                                "reject_wildcard": True,
                            },
                            "on_fail": "reject",
                            "source_quote": "型号经总则规定的型号归一化后，应与商品申报型号一致。",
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
                            "source_quote": f"包装最长边不小于 {threshold} 毫米时",
                        },
                        {
                            "step_id": "check_dates",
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
                            "source_quote": "有效起始日不得晚于有效截止日",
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
                        "pass": ["全部满足或不适用"],
                        "reject": ["明确不满足"],
                        "ambiguous": ["冲突或不可读"],
                    },
                    "clarifications": [],
                },
            }
        elif rid == "R059":
            payload = {
                "source_quotes": [quote],
                "sop": {
                    "applicability": {"op": "always_true"},
                    "facts_to_check": [
                        {
                            "fact_id": "front_circle",
                            "target_roles": ["package_photos"],
                            "group_by_label_box": False,
                            "fields": ["空心圆"],
                            "visual_checks": ["icon_count_exact"],
                        }
                    ],
                    "evidence_requirements": ["保留正面视图引用"],
                    "normalization": ["cap.text_norm@1.0.0"],
                    "params": {"expected_count": 1},
                    "checks": [
                        {
                            "step_id": "check_circle",
                            "phase": "compliance",
                            "cap_id": "cap.spatial_visual",
                            "cap_version": "1.0.0",
                            "args": {
                                "mode": "icon_count_exact",
                                "visual_facts": "$facts.front_hollow_circle",
                                "params": {"expected_count": "$params.expected_count"},
                            },
                            "on_fail": "reject",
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
                    "label_conditions": {"pass": ["非蓝有圆"], "reject": ["非蓝无圆"], "ambiguous": ["蓝色冲突"]},
                    "clarifications": [
                        {
                            "clarification_id": "clr_r059",
                            "gap_type": "peer_conflict",
                            "trigger_condition": {"op": "eq", "field": "color", "value": "蓝色"},
                            "result_label": "ambiguous",
                            "reason_code": "rule_semantic_gap_clarification",
                            "message": "蓝色练习盒触发同级冲突条款。",
                            "source_quotes": [quote],
                            "non_gap_fallback": "continue_checks",
                        }
                    ],
                },
            }
        elif rid == "R060":
            payload = {
                "source_quotes": [quote],
                "sop": {
                    "applicability": {"op": "always_true"},
                    "facts_to_check": [
                        {
                            "fact_id": "model_loc",
                            "target_roles": ["package_photos", "tag_photos"],
                            "group_by_label_box": False,
                            "fields": ["型号"],
                            "visual_checks": [],
                        }
                    ],
                    "evidence_requirements": ["保留载体位置引用"],
                    "normalization": ["cap.text_norm@1.0.0"],
                    "params": {},
                    "checks": [
                        {
                            "step_id": "check_outer_model",
                            "phase": "compliance",
                            "cap_id": "cap.model_norm",
                            "cap_version": "1.0.0",
                            "args": {"actual": "$facts.outer_package.model", "declared": None, "reject_wildcard": True},
                            "on_fail": "reject",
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
                    "label_conditions": {"pass": ["在外包装"], "reject": ["均无型号"], "ambiguous": ["仅附签未定义较小"]},
                    "clarifications": [
                        {
                            "clarification_id": "clr_r060",
                            "gap_type": "undefined_threshold",
                            "trigger_condition": {"op": "eq", "field": "facts.model_carrier", "value": "attached_tag"},
                            "result_label": "ambiguous",
                            "reason_code": "rule_semantic_gap_clarification",
                            "message": "原文未定义较小的尺寸范围。",
                            "source_quotes": ["本规则及任务附件未定义“较小”的尺寸范围或判别方法。"],
                            "non_gap_fallback": "continue_checks",
                        }
                    ],
                },
            }
        else:
            # Assign date_interval capability to date-related rules so selective rebuild tests transitive deps
            use_date = any(k in rtext for k in ("日期", "有效期", "撤回", "生产日期"))
            cap_id = "cap.date_interval" if use_date else "cap.pattern_format"
            args = (
                {
                    "mode": "closed_interval",
                    "target_date": "$metadata.review_date",
                    "start_date": "$facts.start_date",
                    "end_date": "$facts.end_date",
                }
                if use_date
                else {"raw": "$facts.field_value", "pattern": "$params.rule_pattern"}
            )
            params = {} if use_date else {"rule_pattern": ".+"}
            payload = {
                "source_quotes": [quote],
                "sop": {
                    "applicability": {"op": "always_true"},
                    "facts_to_check": [
                        {
                            "fact_id": "primary_fact",
                            "target_roles": pkt.get("material_role_candidates", ["package_photos"])[:2],
                            "group_by_label_box": False,
                            "fields": ["核验字段"],
                            "visual_checks": [],
                        }
                    ],
                    "evidence_requirements": ["保留有效材料引用与 fact"],
                    "normalization": ["cap.text_norm@1.0.0"],
                    "params": params,
                    "checks": [
                        {
                            "step_id": "primary_check",
                            "phase": "compliance",
                            "cap_id": cap_id,
                            "cap_version": "1.0.0",
                            "args": args,
                            "on_fail": "reject",
                            "source_quote": quote,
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
                        "pass": ["全部满足"],
                        "reject": ["明确不满足"],
                        "ambiguous": ["证据不足"],
                    },
                    "clarifications": [],
                },
            }
        return json.dumps(payload, ensure_ascii=False), {"total_tokens": 50}

    return _stub


@unittest.skipUnless(has_data_pack(), "Requires external data pack")
class TestPhase3E2EBuild(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="o2_vigor_e2e_"))
        self.rules_path = OFFICIAL_DIR / "rules.jsonl"
        self.config_path = OFFICIAL_DIR / "config.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_1_full_62_clean_build_ledger_and_official_hash(self) -> None:
        out_dir = self.tmp_dir / "build_v1"
        summary = run_build_cli(
            rules=self.rules_path,
            config=self.config_path,
            out=out_dir,
            llm_client=_make_deterministic_compiler_stub(),
            max_workers=4,
            activate=True,
        )
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["valid_rules_count"], 62)
        self.assertEqual(summary["compiled_count"], 62)
        self.assertEqual(summary["failed_count"], 0)
        self.assertEqual(summary["import_errors"], [])

        # Verify official artifact_hash.path_digest matches root_sha256
        self.assertEqual(summary["root_sha256"], path_digest(out_dir))

        # Verify artifact_manifest.json entries (no self-reference, all 62 hashes exact)
        manifest = json.loads((out_dir / "artifact_manifest.json").read_text(encoding="utf-8"))
        entries = manifest["entries"]
        self.assertEqual(len(entries), 62)
        for entry in entries:
            self.assertNotIn(entry["path"], ("", ".", "./"))
            self.assertEqual(entry["sha256"], path_digest(out_dir / entry["path"]))

        # Verify B001@3.0 and B001@3.1 coexist & version_diffs captured 100 -> 80
        impact = json.loads((out_dir / "impact_analysis.json").read_text(encoding="utf-8"))
        b001_diffs = [d for d in impact["version_diffs"] if d["rule_id"] == "B001"]
        self.assertEqual(len(b001_diffs), 1)
        self.assertEqual(
            b001_diffs[0]["param_changes"]["small_package_threshold_mm"],
            {"before": 100, "after": 80},
        )

        # Verify ledger_60.csv strictly matches 11 columns & exact R001-R060
        with (out_dir / "ledger_60.csv").open("r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            self.assertEqual(reader.fieldnames, LEDGER_60_COLUMNS)
            rows = list(reader)
        self.assertEqual(len(rows), 60)
        self.assertEqual([r["rule_id"] for r in rows], [f"R{i:03d}" for i in range(1, 61)])
        for row in rows:
            self.assertEqual(row["build_status"], "built")
            self.assertEqual(row["accuracy"], "")
            self.assertEqual(row["machine_review_rate"], "")

    def test_2_bad_rule_line_isolation_reports_exact_line_numbers(self) -> None:
        bad_rules_file = self.tmp_dir / "rules_with_bad_lines.jsonl"
        orig_lines = self.rules_path.read_text(encoding="utf-8").splitlines()
        injected = [
            "{not valid json at all",  # line 1 -> invalid_json
            '{"rule_id": "BAD1", "version": "3.0", "rule_text": "a", "rule_text": "dup"}',  # line 2 -> duplicate key
            '{"rule_id": "BAD2", "version": "3.0", "rule_text": "   "}',  # line 3 -> missing_required_fields
            *orig_lines,
            orig_lines[0],  # duplicate B001@3.0 -> duplicate_rule_version
        ]
        bad_rules_file.write_text("\n".join(injected) + "\n", encoding="utf-8")

        out_dir = self.tmp_dir / "build_isolated"
        summary = run_build_cli(
            rules=bad_rules_file,
            config=self.config_path,
            out=out_dir,
            llm_client=_make_deterministic_compiler_stub(),
            max_workers=1,
        )
        self.assertEqual(summary["compiled_count"], 62)
        self.assertEqual(len(summary["import_errors"]), 4)
        err_by_line = {e["line_no"]: e["error_code"] for e in summary["import_errors"]}
        self.assertEqual(err_by_line[1], "invalid_json")
        self.assertEqual(err_by_line[2], "invalid_json")
        self.assertEqual(err_by_line[3], "missing_required_fields")
        self.assertEqual(err_by_line[len(injected)], "duplicate_rule_version")

    def test_3_crash_resume_idempotent_retry_and_persistence(self) -> None:
        out_dir = self.tmp_dir / "build_resume"
        state_db = self.tmp_dir / "state.db"

        # Run 1: fail after 20 rules (simulating interrupted batch)
        calls_run1: list[str] = []
        summary1 = run_build_cli(
            rules=self.rules_path,
            config=self.config_path,
            out=out_dir,
            state_db=state_db,
            llm_client=_make_deterministic_compiler_stub(call_log=calls_run1, fail_after=20),
            max_workers=1,
            max_retries=0,
        )
        self.assertEqual(summary1["compiled_count"], 20)
        self.assertEqual(summary1["failed_count"], 42)
        job_id = summary1["job_id"]

        # Run 2: resume same job_id -> must NOT recompile the 20 already-built rules!
        calls_run2: list[str] = []
        summary2 = run_build_cli(
            rules=self.rules_path,
            config=self.config_path,
            out=out_dir,
            resume_job_id=job_id,
            state_db=state_db,
            llm_client=_make_deterministic_compiler_stub(call_log=calls_run2),
            max_workers=1,
        )
        self.assertEqual(summary2["status"], "completed")
        self.assertEqual(summary2["compiled_count"], 62)
        self.assertEqual(len(calls_run2), 42)
        self.assertTrue(set(calls_run1).isdisjoint(set(calls_run2)))

        # Verify idempotent retry & 4-class persistence across fresh BuildJobStore restart
        store = BuildJobStore(state_db)
        try:
            t1 = store.retry_single_rule("R001", "3.0", job_id=job_id)
            t2 = store.retry_single_rule("R001", "3.0", job_id=job_id)
            self.assertEqual(t1, t2)  # idempotent while running
            store.complete_retry_task(t1, "failed", {"reason": "test_fail"})
            t3 = store.retry_single_rule("R001", "3.0", job_id=job_id)
            self.assertNotEqual(t1, t3)
            self.assertEqual(len(store.get_retry_history("R001@3.0")), 2)

            store.record_eval_iter("eval-1", "evaluate", summary2["version_id"], {"Q": 0.95})
            snap = store.snapshot_all_objects()
            self.assertEqual(len(snap["rules"]), 62)
            self.assertEqual(len(snap["build_jobs"]), 1)
            self.assertGreaterEqual(len(snap["artifact_versions"]), 1)
            self.assertEqual(len(snap["eval_iter_records"]), 1)
        finally:
            store.close()

    def test_4_incremental_selective_rebuild_and_transitive_impact(self) -> None:
        # Prepare an isolated copy of capabilities_dir so we can mutate one file safely
        cap_copy = self.tmp_dir / "caps"
        shutil.copytree(CAP_DIR, cap_copy)

        # Build v1 (full build)
        build_v1 = self.tmp_dir / "build_v1"
        s1 = run_build_cli(
            rules=self.rules_path,
            config=self.config_path,
            out=build_v1,
            capabilities_dir=cap_copy,
            llm_client=_make_deterministic_compiler_stub(),
            max_workers=4,
        )
        self.assertEqual(s1["compiled_count"], 62)

        # Mutate date_ops.py (cap.date_interval) AND modify R001@3.0 rule_text
        date_ops_file = cap_copy / "date_ops.py"
        date_ops_file.write_text(
            date_ops_file.read_text(encoding="utf-8") + "\n# minor comment change for incremental test\n",
            encoding="utf-8",
        )
        modified_rules = self.tmp_dir / "rules_v2.jsonl"
        lines_v2 = []
        for line in self.rules_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj["rule_id"] == "R001":
                obj["rule_text"] = obj["rule_text"] + "（增量修订备注）"
            lines_v2.append(json.dumps(obj, ensure_ascii=False))
        modified_rules.write_text("\n".join(lines_v2) + "\n", encoding="utf-8")

        # Build v2 incrementally referencing build_v1
        build_v2 = self.tmp_dir / "build_v2"
        calls_v2: list[str] = []
        s2 = run_build_cli(
            rules=modified_rules,
            config=self.config_path,
            out=build_v2,
            prev_build_dir=build_v1,
            capabilities_dir=cap_copy,
            llm_client=_make_deterministic_compiler_stub(call_log=calls_v2),
            max_workers=1,
        )
        impact = s2["impact_analysis"]
        self.assertEqual(impact["mode"], "incremental_build")
        self.assertEqual(impact["changed_sources"], ["R001@3.0"])
        self.assertEqual(impact["changed_capabilities"], ["cap.date_interval@1.0.0"])
        self.assertIn("R001@3.0", impact["affected_rules"])
        self.assertIn("B001@3.0", impact["affected_rules"])
        self.assertGreater(len(impact["reused_rules"]), 30)
        # Only affected rules were recompiled by LLM
        self.assertEqual(sorted(calls_v2), sorted(impact["affected_rules"]))

        # Verify unaffected rule's artifact SHA256 is byte-for-byte identical between v1 and v2
        unaffected = impact["reused_rules"][0]
        self.assertEqual(
            path_digest(build_v1 / "engine" / "rules" / f"{unaffected}.json"),
            path_digest(build_v2 / "engine" / "rules" / f"{unaffected}.json"),
        )

    def test_5_version_activation_tamper_detection_and_rollback(self) -> None:
        reg_path = self.tmp_dir / "version_registry.json"
        b1 = self.tmp_dir / "rel_v1"
        b2 = self.tmp_dir / "rel_v2"

        s1 = run_build_cli(
            rules=self.rules_path,
            config=self.config_path,
            out=b1,
            registry_path=reg_path,
            llm_client=_make_deterministic_compiler_stub(),
            activate=True,
        )
        # Modify one rule for v2 so root_sha256 differs
        r2_file = self.tmp_dir / "rules_r2.jsonl"
        lines = self.rules_path.read_text(encoding="utf-8").splitlines()
        first = json.loads(lines[0])
        first["rule_text"] += " "
        lines[0] = json.dumps(first, ensure_ascii=False)
        r2_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        s2 = run_build_cli(
            rules=r2_file,
            config=self.config_path,
            out=b2,
            prev_build_dir=b1,
            registry_path=reg_path,
            llm_client=_make_deterministic_compiler_stub(),
            activate=True,
        )
        reg = VersionRegistry(reg_path)
        self.assertEqual(reg.get_active_release()["version_id"], s2["version_id"])

        # Rollback to v1 by root_sha256
        rolled = reg.rollback_to_version(s1["root_sha256"])
        self.assertEqual(rolled["version_id"], s1["version_id"])
        self.assertEqual(reg.get_active_release()["root_sha256"], s1["root_sha256"])
        self.assertEqual(path_digest(b1), s1["root_sha256"])

        # Tamper with b2 -> activation must be rejected!
        (b2 / "tamper.txt").write_text("evil", encoding="utf-8")
        with self.assertRaises(ValueError):
            reg.activate_version(s2["version_id"])


if __name__ == "__main__":
    unittest.main()
