"""Configurable test resource paths and availability predicates for clean-clone compatibility (F09).

Environment overrides:
  - O2_DATA_PACK_DIR: path to `O2_AI商品审核官_资料包`
  - O2_BASELINE_BUILD_DIR: path to sealed BUILD_DIR fixture (default: runs/baseline_build)
  - O2_BASE_PREDS_PATH / O2_CAND_PREDS_PATH: optional prediction JSONL fixtures for comparison tests
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DATA_PACK_DIR = Path(
    os.environ.get("O2_DATA_PACK_DIR")
    or (REPO_ROOT.parent / "赛题数据" / "O2_AI商品审核官_资料包")
)
RULES_PACK_DIR = DATA_PACK_DIR / "01_规则包"
RULES_60_PATH = RULES_PACK_DIR / "进阶规则60条.jsonl"
OFFICIAL_MIN_DIR = DATA_PACK_DIR / "04_最小对接样例"
DEV_DIR = DATA_PACK_DIR / "03_公开开发集"
DEV_INPUTS_DIR = DEV_DIR / "inputs"
DEV_INPUTS_JSONL = DEV_INPUTS_DIR / "audit_inputs.jsonl"
DEV_REFS_JSONL = DEV_DIR / "references" / "audit_gold.jsonl"
DEV_REF_PREDS_JSONL = DEV_DIR / "reference_predictions.jsonl"
ANNOTATE_SAMPLE_DIR = DEV_DIR / "标注样例"

_DEFAULT_BASELINE = (
    (REPO_ROOT / "runs" / "baseline_build")
    if (REPO_ROOT / "runs" / "baseline_build" / "artifact_manifest.json").is_file()
    else (REPO_ROOT / "deliverables" / "baseline_build")
)
BASELINE_BUILD_DIR = Path(
    os.environ.get("O2_BASELINE_BUILD_DIR") or _DEFAULT_BASELINE
)

BASE_PREDS_V5 = Path(
    os.environ.get("O2_BASE_PREDS_PATH")
    or (REPO_ROOT / "runs" / "dev_infer_predictions_v5.jsonl")
)
CAND_PREDS_V6 = Path(
    os.environ.get("O2_CAND_PREDS_PATH")
    or (REPO_ROOT / "runs" / "dev_infer_predictions_v6.jsonl")
)


def has_data_pack() -> bool:
    return (
        DEV_INPUTS_JSONL.is_file()
        and DEV_REFS_JSONL.is_file()
        and RULES_60_PATH.is_file()
        and (OFFICIAL_MIN_DIR / "rules.jsonl").is_file()
    )


def has_baseline_build() -> bool:
    return (BASELINE_BUILD_DIR / "artifact_manifest.json").is_file()


def has_dev_preds_pair() -> bool:
    return BASE_PREDS_V5.is_file() and CAND_PREDS_V6.is_file()
