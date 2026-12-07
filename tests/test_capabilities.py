"""Comprehensive unit tests for Layer 1 deterministic capabilities (engine/capabilities)."""

from __future__ import annotations

import json
import re
import unittest
from decimal import Decimal
from pathlib import Path

from engine.capabilities import (
    export_capability_catalog,
    resolve_capability,
)
from engine.capabilities.applicability import evaluate_applicability
from engine.capabilities.carrier_spatial import (
    check_carrier_threshold,
    check_spatial_geometry,
)
from engine.capabilities.cross_source import (
    check_cross_source_consistency,
    detect_valid_conflicts,
    filter_valid_records,
)
from engine.capabilities.date_ops import (
    check_date_in_closed_interval,
    check_date_plus_days,
    check_withdrawal_boundary,
    parse_strict_date,
)
from engine.capabilities.evidence import (
    build_evidence_item,
    deduplicate_evidence,
    validate_bbox,
)
from engine.capabilities.format_phrase import (
    check_fixed_phrases,
    check_regex_format,
)
from engine.capabilities.text_model import (
    compare_model,
    normalize_model,
    normalize_text,
)
from engine.capabilities.unit_numeric import (
    check_numeric_relation,
    convert_unit,
)
from engine.official.artifact_hash import path_digest

REPO_ROOT = Path(__file__).resolve().parent.parent
CAP_DIR = REPO_ROOT / "engine" / "capabilities"


class TestEvidenceCapability(unittest.TestCase):
    def test_validate_bbox_rejects_booleans_and_bad_boxes(self) -> None:
        self.assertEqual(validate_bbox(None), (True, None))
        self.assertEqual(validate_bbox([0.0, 0.1, 0.5, 0.9]), (True, None))

        # Booleans must be strictly blocked
        ok, _ = validate_bbox([True, 0.1, 0.5, 0.9])  # type: ignore[list-item]
        self.assertFalse(ok)
        ok, _ = validate_bbox([0.0, False, 0.5, 0.9])  # type: ignore[list-item]
        self.assertFalse(ok)

        # Reversed / empty / out-of-bounds / NaN
        self.assertFalse(validate_bbox([0.5, 0.1, 0.5, 0.9])[0])
        self.assertFalse(validate_bbox([0.6, 0.1, 0.4, 0.9])[0])
        self.assertFalse(validate_bbox([-0.1, 0.1, 0.5, 0.9])[0])
        self.assertFalse(validate_bbox([0.0, 0.1, 1.1, 0.9])[0])
        self.assertFalse(validate_bbox([float("nan"), 0.1, 0.5, 0.9])[0])

    def test_build_evidence_item_blocks_bool_page_and_invalid_material(self) -> None:
        valid_mats = {"mat_a": {1, 2}}
        item = build_evidence_item(
            "mat_a", 1, "型号: AB-10", bbox=[0.1, 0.2, 0.4, 0.5], valid_materials=valid_mats
        )
        self.assertEqual(item["material_id"], "mat_a")
        self.assertEqual(item["page_index"], 1)
        self.assertEqual(item["bbox"], [0.1, 0.2, 0.4, 0.5])

        # Boolean page_index must raise
        with self.assertRaises(ValueError):
            build_evidence_item("mat_a", True, "fact")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            build_evidence_item("mat_a", 0, "fact")
        with self.assertRaises(ValueError):
            build_evidence_item("mat_a", 1, "   ")
        with self.assertRaises(ValueError):
            build_evidence_item("mat_missing", 1, "fact", valid_materials=valid_mats)
        with self.assertRaises(ValueError):
            build_evidence_item("mat_a", 3, "fact", valid_materials=valid_mats)

    def test_deduplicate_evidence(self) -> None:
        e1 = build_evidence_item("m1", 1, "f1", [0.1, 0.1, 0.2, 0.2])
        e2 = build_evidence_item("m1", 1, "f1", [0.1, 0.1, 0.2, 0.2])
        e3 = build_evidence_item("m1", 1, "f2")
        deduped = deduplicate_evidence([e1, e2, e3])
        self.assertEqual(len(deduped), 2)
        self.assertEqual(deduped[0]["fact"], "f1")
        self.assertEqual(deduped[1]["fact"], "f2")


class TestTextAndModelCapability(unittest.TestCase):
    def test_normalize_text_and_model(self) -> None:
        self.assertEqual(normalize_text("  型号：ＡＢ-１  "), "型号:AB-1")
        self.assertEqual(normalize_model("  ab - 12  "), "AB12")
        # O/0 and I/1 must NEVER be equated
        self.assertNotEqual(normalize_model("DL-O1"), normalize_model("DL-01"))
        self.assertNotEqual(normalize_model("DL-I1"), normalize_model("DL-11"))

    def test_compare_model(self) -> None:
        res_ok = compare_model("dl - 01", "DL01")
        self.assertEqual(res_ok["status"], "pass")
        self.assertEqual(res_ok["capability_ref"], "cap.model_norm@1.0.0")

        res_o0 = compare_model("DL-O1", "DL-01")
        self.assertEqual(res_o0["status"], "reject")

        res_i1 = compare_model("DL-I0", "DL-10")
        self.assertEqual(res_i1["status"], "reject")

        res_wc = compare_model("DL-10*", "DL-10", reject_wildcard=True)
        self.assertEqual(res_wc["status"], "reject")
        self.assertEqual(res_wc["reason_code"], "model_wildcard_rejected")

        res_series = compare_model("DL系列", "DL-10", reject_wildcard=True)
        self.assertEqual(res_series["status"], "reject")

        res_unread = compare_model(None, "DL-10", actual_unreadable=True)
        self.assertEqual(res_unread["status"], "ambiguous")


class TestDateCapability(unittest.TestCase):
    def test_parse_strict_date(self) -> None:
        self.assertIsNotNone(parse_strict_date("2026-02-28"))
        self.assertIsNone(parse_strict_date("2026-02-29"))  # 2026 not leap year
        self.assertIsNone(parse_strict_date("2026-02-30"))
        self.assertIsNone(parse_strict_date("2026-13-01"))
        self.assertIsNotNone(parse_strict_date("2024-02-29"))  # leap year

    def test_closed_interval_and_plus_days(self) -> None:
        # Exact endpoints inclusive
        self.assertEqual(
            check_date_in_closed_interval("2026-01-01", "2026-01-01", "2026-12-31")["status"],
            "pass",
        )
        self.assertEqual(
            check_date_in_closed_interval("2026-12-31", "2026-01-01", "2026-12-31")["status"],
            "pass",
        )
        self.assertEqual(
            check_date_in_closed_interval("2027-01-01", "2026-01-01", "2026-12-31")["status"],
            "reject",
        )
        self.assertEqual(
            check_date_in_closed_interval("2026-06-01", "2026-12-31", "2026-01-01")["status"],
            "reject",
        )
        self.assertEqual(
            check_date_in_closed_interval("2026-06-01", "2026-02-30", "2026-12-31")["status"],
            "reject",
        )

        self.assertEqual(check_date_plus_days("2026-01-31", "2026-01-01", 30)["status"], "pass")
        self.assertEqual(check_date_plus_days("2026-02-01", "2026-01-01", 30)["status"], "reject")

    def test_withdrawal_boundary(self) -> None:
        # Withdrawal before issue -> ambiguous
        r1 = check_withdrawal_boundary("2026-05-01", "2026-02-01", "2026-03-01", "2026-01-01", "2026-12-31")
        self.assertEqual(r1["status"], "ambiguous")
        # Review on withdrawal day -> reject
        r2 = check_withdrawal_boundary("2026-06-01", "2026-06-01", "2026-01-01", "2026-01-01", "2026-12-31")
        self.assertEqual(r2["status"], "reject")
        # Review before withdrawal and within validity -> pass
        r3 = check_withdrawal_boundary("2026-05-31", "2026-06-01", "2026-01-01", "2026-01-01", "2026-12-31")
        self.assertEqual(r3["status"], "pass")


class TestUnitAndNumericCapability(unittest.TestCase):
    def test_convert_unit_decimal(self) -> None:
        table = {("L", "mL"): "1000", ("kg", "g"): "1000", ("cm", "mm"): "10"}
        self.assertEqual(convert_unit("1.25", "L", "mL", table), Decimal("1250.00"))
        self.assertEqual(convert_unit(2.5, "kg", "g", table), Decimal("2500.0"))
        self.assertEqual(convert_unit("10", "cm", "mm", table), Decimal("100"))
        # Unlisted conversion rejected
        self.assertIsNone(convert_unit("10", "mm", "cm", table))
        self.assertIsNone(convert_unit(True, "L", "mL", table))  # type: ignore[arg-type]

    def test_numeric_relations(self) -> None:
        self.assertEqual(
            check_numeric_relation({"a": "100.0", "b": 100}, "exact_equal")["status"],
            "pass",
        )
        self.assertEqual(
            check_numeric_relation({"a": "100.01", "b": 100}, "exact_equal")["status"],
            "reject",
        )
        self.assertEqual(
            check_numeric_relation({"a": 5, "b": 10}, "le_positive")["status"],
            "pass",
        )
        self.assertEqual(
            check_numeric_relation({"a": 0, "b": 10}, "le_positive")["status"],
            "reject",
        )
        self.assertEqual(
            check_numeric_relation({"items": ["33.3", "33.3", "33.4"]}, "sum_percent_100")["status"],
            "pass",
        )
        # Missing item must NOT be treated as 0
        self.assertEqual(
            check_numeric_relation({"items": ["100", None]}, "sum_percent_100")["status"],
            "reject",
        )
        # Exact 1% relative tolerance boundary -> pass
        self.assertEqual(
            check_numeric_relation({"a": "99", "b": "100"}, "relative_tolerance", {"max_rel_diff": "0.01"})["status"],
            "pass",
        )
        # Slightly over 1% -> reject
        self.assertEqual(
            check_numeric_relation({"a": "98.99", "b": "100"}, "relative_tolerance", {"max_rel_diff": "0.01"})["status"],
            "reject",
        )


class TestFormatCarrierCrossSourceAndApplicability(unittest.TestCase):
    def test_format_and_fixed_phrases(self) -> None:
        self.assertEqual(check_regex_format("QLAB-001234", r"^QLAB-\d{6}$")["status"], "pass")
        self.assertEqual(check_regex_format("qlab-001234", r"^QLAB-\d{6}$")["status"], "reject")
        self.assertEqual(
            check_regex_format("20260230-001", r"^\d{8}-\d{3}$", date_prefix_fmt="%Y%m%d")["status"],
            "reject",
        )
        self.assertEqual(
            check_regex_format("20260228-001", r"^\d{8}-\d{3}$", date_prefix_fmt="%Y%m%d")["status"],
            "pass",
        )
        self.assertEqual(
            check_fixed_phrases(
                ["步骤1：充电\n步骤2：开机"],
                required=["充电前阅读说明"],
            )["status"],
            "reject",
        )
        self.assertEqual(
            check_fixed_phrases(
                ["充电前\n阅读说明"],
                required=["充电前阅读说明"],
                allow_line_break=True,
            )["status"],
            "pass",
        )
        self.assertEqual(
            check_fixed_phrases(
                ["可水洗", "不可水洗"],
                forbidden_pairs=[("可水洗", "不可水洗")],
            )["status"],
            "reject",
        )
        self.assertEqual(
            check_fixed_phrases(
                ["第一步 第二步 第三步"],
                ordered_steps=["第一步", "第二步", "第三步"],
            )["status"],
            "pass",
        )

    def test_carrier_threshold_and_spatial(self) -> None:
        # 90mm under 100mm threshold -> attached tag connected allowed
        self.assertEqual(
            check_carrier_threshold(90, 100, False, True, True)["status"], "pass"
        )
        # 90mm under 80mm threshold -> must be outer package -> reject
        self.assertEqual(
            check_carrier_threshold(90, 80, False, True, True)["status"], "reject"
        )
        # Unknown size -> ambiguous
        self.assertEqual(
            check_carrier_threshold(None, 100, True, False, None)["status"], "ambiguous"
        )
        # Exact midline 0.5 allowed for upper_half
        self.assertEqual(
            check_spatial_geometry({"bbox": [0.1, 0.4, 0.3, 0.6]}, "upper_half")["status"],
            "pass",
        )
        # Cut line crossing vs clear
        self.assertEqual(
            check_spatial_geometry(
                {"cut_line": [0.0, 0.5, 1.0, 0.5], "field_bbox": [0.2, 0.4, 0.4, 0.6]},
                "no_cut_line_cross",
            )["status"],
            "reject",
        )
        self.assertEqual(
            check_spatial_geometry(
                {"cut_line": [0.0, 0.1, 1.0, 0.1], "field_bbox": [0.2, 0.4, 0.4, 0.6]},
                "no_cut_line_cross",
            )["status"],
            "pass",
        )

    def test_cross_source_voided_and_conflicts(self) -> None:
        records = [
            {"material_number": "QLAB-000001", "is_voided": False},
            {"material_number": "QLAB-000002", "is_voided": True},
        ]
        self.assertEqual(len(filter_valid_records(records)), 1)
        self.assertEqual(
            detect_valid_conflicts(records, "*", ["material_number"])["status"], "pass"
        )

        conflict_records = [
            {"material_number": "QLAB-000001", "is_voided": False},
            {"material_number": "QLAB-000002", "is_voided": False},
        ]
        self.assertEqual(
            detect_valid_conflicts(conflict_records, "*", ["material_number"])["status"],
            "ambiguous",
        )
        self.assertEqual(
            check_cross_source_consistency(
                {"value": "0015", "low": "10", "high": "20"}, "int_in_closed_range"
            )["status"],
            "pass",
        )

    def test_applicability_and_short_circuit(self) -> None:
        expr = {
            "op": "AND",
            "children": [
                {"op": "eq", "field": "market", "value": "Q"},
                {"op": "eq", "field": "category", "value": "桌面灯"},
                {"op": "eq", "field": "power_mode", "value": "可充电"},
            ],
        }
        # Definite False short-circuits even when power_mode is missing!
        status, missing = evaluate_applicability(expr, {"market": "Q", "category": "台扇"})
        self.assertEqual(status, "not_applicable")
        self.assertEqual(missing, [])

        # No False, but missing power_mode -> unknown
        status2, missing2 = evaluate_applicability(expr, {"market": "Q", "category": "桌面灯"})
        self.assertEqual(status2, "unknown")
        self.assertEqual(missing2, ["power_mode"])

        # All True -> applicable
        status3, missing3 = evaluate_applicability(
            expr, {"market": "Q", "category": "桌面灯", "power_mode": "可充电"}
        )
        self.assertEqual(status3, "applicable")
        self.assertEqual(missing3, [])


class TestRegistryAndZeroHardcodedRuleIds(unittest.TestCase):
    def test_registry_has_all_12_capabilities_and_valid_hashes(self) -> None:
        out_file = CAP_DIR / "cap_registry.json"
        catalog = export_capability_catalog(CAP_DIR, out_path=out_file)
        expected_ids = {
            "cap.applicability_eval",
            "cap.carrier_threshold",
            "cap.cross_source_match",
            "cap.date_interval",
            "cap.evidence_builder",
            "cap.fixed_phrase",
            "cap.model_norm",
            "cap.numeric_relation",
            "cap.pattern_format",
            "cap.spatial_visual",
            "cap.text_norm",
            "cap.unit_convert",
        }
        actual_ids = {card["cap_id"] for card in catalog}
        self.assertEqual(actual_ids, expected_ids)

        for card in catalog:
            self.assertEqual(card["version"], "1.0.0")
            src = CAP_DIR / card["source_file"]
            self.assertEqual(card["code_sha256"], path_digest(src))
            fn = resolve_capability(card["cap_id"], card["version"])
            self.assertTrue(callable(fn))

        with self.assertRaises(KeyError):
            resolve_capability("cap.non_existent", "1.0.0")

        # Verify persisted JSON matches returned catalog
        loaded = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(loaded, catalog)

    def test_no_hardcoded_rule_ids_in_capabilities(self) -> None:
        rule_id_re = re.compile(r"\b(B001|R0[0-5]\d|R060)\b")
        for py_file in CAP_DIR.glob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            self.assertIsNone(
                rule_id_re.search(content),
                f"Forbidden hardcoded rule_id found in {py_file.name}",
            )


if __name__ == "__main__":
    unittest.main()
