"""L0 Data Transfer Objects & Actionable Error Cards for the Product Web Workbench UI."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class NextAction(BaseModel):
    """Clickable recovery or follow-up action rendered on ActionableErrorCard."""

    label: str
    action_type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class ActionableErrorCard(BaseModel):
    """Unified actionable error card covering all 3 P-UX-03 failure scenes."""

    scene: Literal["rule_import_error", "build_failure", "plugin_failure"]
    failed_target: str
    error_code: str
    reason: str
    next_actions: list[NextAction] = Field(default_factory=list)


class RuleRecord(BaseModel):
    """Persisted rule record (Object Class 1)."""

    rule_uid: str
    rule_id: str
    rule_version: str
    title: str
    rule_group: Literal["base", "advanced"]
    source_path: str
    source_sha256: str
    raw_text: str
    status: str = "active"
    import_batch_id: str
    updated_at: str


class RuleImportErrorRecord(BaseModel):
    """Line-isolated rule import error preserving valid rules."""

    error_id: str
    batch_id: str
    source_file: str
    line_no: int
    record_ref: str
    error_code: str
    reason: str
    raw_snippet: str = ""
    created_at: str


class RuleImportResponse(BaseModel):
    """Response payload for POST /api/rules/import (P-TASK-01/02/03 & P-UX-03)."""

    batch_id: str
    source_file: str
    processed_count: int
    valid_count: int
    unique_active_count: int
    advanced_unique_count: int
    base_unique_count: int
    error_count: int
    errors: list[RuleImportErrorRecord] = Field(default_factory=list)
    error_card: ActionableErrorCard | None = None


class JobRecord(BaseModel):
    """Persisted build/infer/eval background job (Object Class 2)."""

    job_id: str
    job_type: str
    status: str
    pid: int | None = None
    target_version_id: str | None = None
    artifact_dir: str | None = None
    artifact_sha256: str | None = None
    log_path: str | None = None
    parent_job_id: str | None = None
    total_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    created_at: str
    updated_at: str


class JobItemRecord(BaseModel):
    """Per-rule build item under a job (supports P-TASK-05/06/11)."""

    item_id: str
    job_id: str
    rule_id: str
    rule_version: str
    status: str
    error_code: str | None = None
    error_reason: str | None = None
    artifact_path: str | None = None
    updated_at: str


class JobSummaryResponse(BaseModel):
    """Detailed job + per-status counts + optional filtered items & error card."""

    job: dict[str, Any]
    status_counts: dict[str, int]
    total_count: int
    items: list[dict[str, Any]] = Field(default_factory=list)
    error_card: ActionableErrorCard | None = None


class EvidenceItem(BaseModel):
    """Single localized evidence coordinate entry tied to source material & page."""

    material_id: str
    source_page: int
    image_url: str
    bbox_norm: list[float] | None = None
    bbox_xyxy: list[int] | None = None
    image_width: int
    image_height: int
    fact_text: str
    rule_quote: str = ""


class EvidenceDetailPayload(BaseModel):
    """1:1 payload locking all 5 mandatory P-UX-02 explainability elements."""

    audit_unit_id: str
    rule_id: str
    rule_version: str
    rule_spec_excerpt: str
    rule_full_text: str = ""
    label: str | None = None
    applicability: str | None = None
    execution_status: str = "completed"
    reason_code: str = ""
    reason_text: str = ""
    evidences: list[EvidenceItem] = Field(default_factory=list)
    artifact_version: str = ""
    artifact_sha256: str = ""
    trace_id: str = ""


class VersionComparePayload(BaseModel):
    """Standard version comparison payload passing through evaluate/version_compare."""

    report_id: str
    base_version_id: str
    base_sha256: str
    candidate_version_id: str
    candidate_sha256: str
    fixed_count: int
    new_error_count: int
    unchanged_count: int
    diff_items: list[dict[str, Any]] = Field(default_factory=list)
    report_path: str


class PluginRecord(BaseModel):
    """Persisted plugin toggle record (Object Class 4)."""

    plugin_id: str
    version: str
    schema_version: str
    enabled: bool
    entry_path: str
    timeout_sec: float
    description: str = ""
    updated_at: str


class EvalRunResponse(BaseModel):
    """Result of isolated batch evaluation including call_counts and fault cards."""

    report_id: str
    report_path: str
    executed_plugins: list[str]
    skipped_disabled_plugins: list[str]
    call_counts: dict[str, int]
    read_only_audit: dict[str, Any]
    reports_by_plugin: dict[str, Any]
    error_cards: list[ActionableErrorCard] = Field(default_factory=list)
