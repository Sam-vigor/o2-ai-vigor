"""Global custom exception taxonomy and DAG-traceable ErrorEnvelope (Layer 0).

Strictly separates system/contract failures (execution_status='error', label=None)
from business uncertainty (execution_status='completed', label='ambiguous').
"""

from __future__ import annotations

from typing import Any


def _normalize_upstream_ref(upstream_ref: dict[str, Any] | None) -> dict[str, Any]:
    base: dict[str, Any] = {
        "rule_key": None,
        "artifact_sha256": None,
        "step_id": None,
        "cap_ref": None,
        "material_id": None,
    }
    if isinstance(upstream_ref, dict):
        base.update(upstream_ref)
    return base


class AuditRuntimeError(Exception):
    """Base class for all structured runtime exceptions in the infer pipeline."""

    default_error_code: str = "ERR_UNEXPECTED_RUNTIME"
    default_stage: str = "infer.runtime"
    default_retryable: bool = False
    default_dag_traceable: bool = False

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        retryable: bool | None = None,
        upstream_ref: dict[str, Any] | None = None,
        dag_traceable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = str(message).strip() or self.default_error_code
        self.error_code = (error_code or self.default_error_code).strip()[:256]
        self.stage = (stage or self.default_stage).strip()
        self.retryable = self.default_retryable if retryable is None else bool(retryable)
        self.upstream_ref = _normalize_upstream_ref(upstream_ref)
        self.dag_traceable = (
            self.default_dag_traceable if dag_traceable is None else bool(dag_traceable)
        )

    def to_envelope(self) -> dict[str, Any]:
        """Serialize exception into standardized ErrorEnvelope for .trace.jsonl."""
        return {
            "error_class": self.__class__.__name__,
            "error_code": self.error_code,
            "stage": self.stage,
            "retryable": self.retryable,
            "message": self.message,
            "upstream_ref": dict(self.upstream_ref),
            "dag_traceable": self.dag_traceable,
        }


class InputContractError(AuditRuntimeError):
    """Invalid task schema, missing identifiers, or unsafe material relative path."""

    default_error_code = "ERR_INPUT_CONTRACT"
    default_stage = "infer.module_1_loader"
    default_retryable = False
    default_dag_traceable = False


class ArtifactBindingError(AuditRuntimeError):
    """Missing/tampered BUILD_DIR manifest, hash mismatch, missing rule/capability."""

    default_error_code = "ERR_ARTIFACT_BINDING"
    default_stage = "infer.module_1_loader"
    default_retryable = False
    default_dag_traceable = True


class MediaIOError(AuditRuntimeError):
    """Missing media file, broken image/PDF decode, or out-of-range page_index."""

    default_error_code = "ERR_MEDIA_IO"
    default_stage = "infer.module_3_vision"
    default_retryable = False
    default_dag_traceable = False


class PerceptionToolError(AuditRuntimeError):
    """OCR engine crash, VLM/LLM timeout, HTTP gateway error, or malformed slot JSON."""

    default_error_code = "ERR_PERCEPTION_TOOL"
    default_stage = "infer.module_4_perception"
    default_retryable = False
    default_dag_traceable = False


class SopExecutionError(AuditRuntimeError):
    """Compiled SOP parameter mismatch, dangling $params ref, or capability contract error."""

    default_error_code = "ERR_SOP_EXEC"
    default_stage = "infer.module_5_sop_executor"
    default_retryable = False
    default_dag_traceable = True


class OutputContractError(AuditRuntimeError):
    """Final prediction failed contracts.py validation even after bounded self-repair."""

    default_error_code = "ERR_OUTPUT_CONTRACT"
    default_stage = "infer.module_7_guard"
    default_retryable = False
    default_dag_traceable = False
