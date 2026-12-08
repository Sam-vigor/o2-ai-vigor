"""Layer 0: data trays and the IterateError dictionary for the `iterate` stage.

Pure data/exception definitions. No I/O, no model calls, no rule_id hardcoding.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.3.1"
DECISIONS = ("accept", "reject", "defer")
ACTIONS = ("changed", "no_change")

# Path tokens that must never appear in the tail of any input path handed to iterate (B-ITER-04).
FORBIDDEN_PATH_TOKENS = ("references", "protected", "regression", "final", "gold")
FORBIDDEN_GLOBS = tuple(f"*{t}*" for t in FORBIDDEN_PATH_TOKENS)

ERROR_CATEGORIES = (
    "baseline_sop_omission",
    "policy_violation_proposal",
    "unauthorized_threshold",
    "conflict_override_violation",
    "voided_as_valid_violation",
    "occlusion_bypass_violation",
    "sample_hardcode_violation",
    "confusable_equivalence_violation",
    "appearance_inference_violation",
    "rule_override_violation",
    "already_correct_redundant",
    "insufficient_evidence_defer",
    "out_of_scope_defer",
    "unanchored_accept_defer",
    "unsafe_patch_defer",
    "regression_fused_defer",
    "regression_check_unavailable_defer",
    "patch_ineffective_defer",
    "unit_not_in_repair_input",
    "llm_unavailable_defer",
)


# --------------------------------------------------------------------------- errors
class IterateError(Exception):
    """Base class of all structured iterate failures (never swallowed, never faked as no_change)."""

    code = "ITER_E000"

    def __init__(self, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.message = str(message)
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_class": type(self).__name__,
            "error_code": self.code,
            "message": self.message,
            "detail": self.detail,
        }


class BaselineHashMismatchError(IterateError):
    code = "ITER_E001"


class CandidateDirExistsError(IterateError):
    code = "ITER_E002"


class FeedbackSchemaError(IterateError):
    code = "ITER_E003"


class ProtectedDataAccessError(IterateError):
    code = "ITER_E004"


class BaselineInferenceError(IterateError):
    code = "ITER_E005"


class UnsafePatchScopeError(IterateError):
    code = "ITER_E006"


class ManifestSealError(IterateError):
    code = "ITER_E007"


class LocalRegressionDetectedError(IterateError):
    code = "ITER_E008"


# --------------------------------------------------------------------------- trays
def _plain(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


class _Plain:
    def to_dict(self) -> dict[str, Any]:
        return _plain(self)


@dataclass
class IterateRequest(_Plain):
    base_dir: Path
    feedback_path: Path
    input_path: Path
    out_dir: Path
    forbidden_globs: tuple[str, ...] = FORBIDDEN_GLOBS


@dataclass
class BaselineLockSnapshot(_Plain):
    base_dir: Path
    base_artifact_sha256: str
    manifest: dict[str, Any]
    rule_index: dict[str, dict[str, Any]]  # "rule_id@ver" -> {"entry": manifest entry, "compiled": rule json}


@dataclass
class FeedbackItem(_Plain):
    packet_id: str
    audit_unit_id: str
    teacher_proposal: str
    teacher_source: str


@dataclass
class FeedbackPacket(_Plain):
    schema_version: str
    feedback_id: str
    base_artifact_sha256: str
    items: list[FeedbackItem]


@dataclass
class CaseDossier(_Plain):
    feedback_item: FeedbackItem
    unit_input: dict[str, Any] | None
    baseline_prediction: dict[str, Any] | None
    fact_graph: dict[str, Any] | None
    trace_excerpt: dict[str, Any] | None
    rule_id: str | None
    rule_version: str | None
    rule_spec_text: str
    general_principles_text: str
    compiled_sop: dict[str, Any] | None
    authority_source: str = "unknown"  # "rule_pack_verified" | "compiled_source_quotes" | "missing"


@dataclass
class ProposalDecision(_Plain):
    packet_id: str
    audit_unit_id: str
    decision: str
    target_rule_id: str | None
    target_rule_version: str | None
    error_category: str
    reason: str
    rule_citations: list[str] = field(default_factory=list)
    patch_intent: str | None = None
    decided_by: str = "deterministic"  # redline | llm | guard | system
    citations_source: str = "verified"


@dataclass
class SurgicalPatchPlan(_Plain):
    rule_id: str
    rule_version: str
    sop_diff: list[dict[str, Any]]
    packet_ids: list[str]
    patch_scope: str = "single_rule_sop_only"
    forbidden_check_passed: bool = False
    rationale: str = ""


@dataclass
class RegressionCheckResult(_Plain):
    passed: bool
    baseline_summary: dict[str, Any]
    candidate_summary: dict[str, Any]
    improved_unit_ids: list[str]
    regressed_unit_ids: list[str]
    new_error_unit_ids: list[str]
    fused_packet_ids: list[str] = field(default_factory=list)
    rerun_unit_ids: list[str] = field(default_factory=list)
    carried_over_unit_ids: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class IterationReport(_Plain):
    schema_version: str
    feedback_id: str
    action: str
    base_artifact_sha256: str
    candidate_artifact_sha256: str
    parent_artifact_sha256: str
    decisions: list[dict[str, Any]]
    summary: dict[str, Any] = field(default_factory=dict)


@dataclass
class BadcaseRecord(_Plain):
    case_id: str
    audit_unit_id: str
    sample_id: str
    rule_id: str
    rule_version: str
    sop_version: str
    artifact_version: str
    previous_label: str | None
    corrected_label: str | None
    correction_status: str
    correction_source: str
    error_category: str
    evidence: list[dict[str, Any]]
    teacher_proposal: dict[str, Any]
    adoption_decision: str
    feedback_time: str
    reason: str = ""
    rule_citations: list[str] = field(default_factory=list)
