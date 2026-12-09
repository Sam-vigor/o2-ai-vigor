"""Unit tests for infer Phase 2: Module 3 deterministic CV/OCR visual toolbox.

Runs directly against real synthetic competition images in 03_公开开发集/inputs/assets/.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from engine.official import contracts
from runtime.exceptions import MediaIOError
from runtime.vision.media_io import load_material_image
from runtime.vision.pipeline import run_visual_toolbox
from tests.test_paths import DEV_INPUTS_DIR as DEV_ASSETS, REPO_ROOT, has_data_pack

VISION_DIR = REPO_ROOT / "runtime" / "vision"


class TestInferPhase2VisualToolbox(unittest.TestCase):
    @unittest.skipUnless(has_data_pack(), "Requires external data pack")
    def test_1_standard_package_label_box_and_ocr(self) -> None:
        img_path = DEV_ASSETS / "assets/s4d59c70bac11cb9a3c8ba16672f21287/fc7d50c929879a3e310e7fa5380901852.png"
        out = run_visual_toolbox(
            {
                "material_id": "m_pkg",
                "page_index": 1,
                "role": "package_photos",
                "media_type": "image/png",
                "abs_path": str(img_path),
            },
            requested_tools={"label_box", "ocr", "occlusion"},
        )
        self.assertGreaterEqual(len(out["label_boxes"]), 1)
        all_text = "\n".join(l["text"] for l in out["ocr_lines"])
        self.assertIn("EDU-753", all_text)
        self.assertIn("QLAB-753826", all_text)
        for line in out["ocr_lines"]:
            self.assertTrue(contracts.bbox_ok(line["bbox"]), f"Invalid OCR bbox: {line}")

        # Both model and material number should be inside the same detected label box
        box_texts = [
            "\n".join(l["text"] for l in b["ocr_lines"]) for b in out["label_boxes"]
        ]
        self.assertTrue(
            any("EDU-753" in t and "QLAB-753826" in t for t in box_texts),
            f"Expected EDU-753 and QLAB-753826 inside same label box, got: {box_texts}",
        )

    @unittest.skipUnless(has_data_pack(), "Requires external data pack")
    def test_2_geometry_triangle_and_dot_outside(self) -> None:
        img_path = DEV_ASSETS / "assets/sbcd7b2e0212c8193b9c5a0a33e29d752/f1ca6e2e375fe2b02d41740081577bac1.png"
        out = run_visual_toolbox(
            {
                "material_id": "m_geo",
                "page_index": 1,
                "role": "package_photos",
                "media_type": "image/png",
                "abs_path": str(img_path),
            },
            requested_tools={"geometry", "ocr"},
        )
        triangles = [s for s in out["geometry_shapes"] if s["shape"] == "triangle"]
        dots = [s for s in out["geometry_shapes"] if s["shape"] == "solid_circle"]
        self.assertGreaterEqual(len(triangles), 1, f"Shapes found: {out['geometry_shapes']}")
        self.assertGreaterEqual(len(dots), 1, f"Shapes found: {out['geometry_shapes']}")
        self.assertEqual(triangles[0]["dots_inside_count"], 0)

    @unittest.skipUnless(has_data_pack(), "Requires external data pack")
    def test_3_matrix_parser_with_hatched_unreadable_cell(self) -> None:
        img_path = DEV_ASSETS / "assets/s20a5efe9a6247b35a059f34170f57eb5/f185bf1c1ef373764bbcd586e44e44089.png"
        out = run_visual_toolbox(
            {
                "material_id": "m_mat",
                "page_index": 1,
                "role": "certificate_pages",
                "media_type": "image/png",
                "abs_path": str(img_path),
            },
            requested_tools={"matrix", "ocr"},
        )
        grid = out["matrix_grid"]
        self.assertIsNotNone(grid)
        self.assertEqual(grid["rows"], ["T3", "T1", "T2"])
        self.assertEqual(grid["cols"], ["P687", "P282", "P133"])
        self.assertEqual(grid["present_pairs"], {"T1": ["P687"], "T2": ["P282"]})
        self.assertEqual(len(grid["unreadable_cells"]), 1)
        u_cell = grid["unreadable_cells"][0]
        self.assertEqual((u_cell["row_label"], u_cell["col_label"]), ("T3", "P133"))
        self.assertTrue(contracts.bbox_ok(u_cell["bbox"]))

    @unittest.skipUnless(has_data_pack(), "Requires external data pack")
    def test_4_matrix_parser_full_match(self) -> None:
        img_path = DEV_ASSETS / "assets/s55fdedb687f4e84e702e5f295ab62ef8/f88ff5a1d871bbe94d7dcd702b0091b5d.png"
        out = run_visual_toolbox(
            {
                "material_id": "m_mat_ok",
                "page_index": 1,
                "role": "certificate_pages",
                "media_type": "image/png",
                "abs_path": str(img_path),
            },
            requested_tools={"matrix", "ocr"},
        )
        grid = out["matrix_grid"]
        self.assertIsNotNone(grid)
        self.assertEqual(len(grid["rows"]), 3)
        self.assertEqual(len(grid["cols"]), 3)
        self.assertEqual(len(grid["unreadable_cells"]), 0)
        self.assertEqual(sum(len(v) for v in grid["present_pairs"].values()), 3)

    def test_5_media_io_error_boundaries(self) -> None:
        with self.assertRaises(MediaIOError):
            load_material_image(Path("non_existent.png"), "image/png", 1)
        with self.assertRaises(MediaIOError):
            load_material_image(Path("non_existent.png"), "image/png", True)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as td:
            bad_png = Path(td) / "corrupt.png"
            bad_png.write_bytes(b"not a png")
            with self.assertRaises(MediaIOError):
                load_material_image(bad_png, "image/png", 1)

    def test_6_no_hardcoded_rule_ids_in_vision_modules(self) -> None:
        rule_id_re = re.compile(r"\b(B001|R0[0-5]\d|R060)\b")
        for py_file in VISION_DIR.glob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            self.assertIsNone(
                rule_id_re.search(content),
                f"Forbidden hardcoded rule_id found in {py_file.name}",
            )


if __name__ == "__main__":
    unittest.main()
