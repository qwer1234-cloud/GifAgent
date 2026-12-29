"""Model-visible input schemas and the unified tool result envelope.

These Pydantic models define exactly what the model may pass: strict
positive integers (no bools/strings), no unknown fields, and never any
namespace, request key, database path or config JSON.  Hidden context is
supplied by the trusted host through :mod:`app.agent.tool_context`.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.task_engine.execution_models import MAX_ERROR_MESSAGE_CHARS

TOOL_ENVELOPE_SCHEMA_VERSION = 1

_MAX_ID_CHARS = 200


class StartCollectionInput(BaseModel):
    """Model-visible arguments of ``start_collection``."""

    model_config = ConfigDict(extra="forbid")

    scope_id: str = Field(min_length=1, max_length=_MAX_ID_CHARS)
    max_videos: int | None = Field(default=None, ge=1, strict=True)
    max_output_per_video: int | None = Field(default=None, ge=1, strict=True)


class ExtractClipInput(BaseModel):
    """Export a time window from an explicitly registered video."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    scope_id: str = Field(min_length=1, max_length=_MAX_ID_CHARS)
    video: str = Field(min_length=1, description="Video path relative to the registered scope directory.")
    start_s: float = Field(ge=0, strict=True)
    end_s: float = Field(gt=0, strict=True)
    format: Literal["gif", "webp"] = "webp"
    quality: int | None = Field(default=None, ge=1, le=100, strict=True,
                                description="WebP quality (defaults to 80). Omit for GIF.")


class JobStatusInput(BaseModel):
    """Model-visible arguments of ``get_job_status``."""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=64)
    detail_limit: int = Field(default=20, ge=1, le=100, strict=True)
    detail_offset: int = Field(default=0, ge=0, strict=True)


class JobResultsInput(BaseModel):
    """Model-visible arguments of ``get_job_results``."""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=64)
    limit: int = Field(default=20, ge=1, le=100, strict=True)
    offset: int = Field(default=0, ge=0, strict=True)


class RecallJobsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_id: str | None = Field(default=None, min_length=1, max_length=_MAX_ID_CHARS)
    limit: int = Field(default=5, ge=1, le=20, strict=True)


class ForgetJobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=64)


class RecallPreferencesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(min_length=1, max_length=_MAX_ID_CHARS)
    preserve_top3: bool = Field(default=True, strict=True)
    limit: int = Field(default=10, ge=1, le=24, strict=True)


def ok_envelope(data: dict[str, Any], *, operation_id: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": TOOL_ENVELOPE_SCHEMA_VERSION,
        "status": "ok",
        "operation_id": operation_id,
        "data": data,
        "error": None,
    }


def pending_envelope(data: dict[str, Any], *, operation_id: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": TOOL_ENVELOPE_SCHEMA_VERSION,
        "status": "pending",
        "operation_id": operation_id,
        "data": data,
        "error": None,
    }


def error_envelope(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Rejected or failed operations never leak an operation id.
    return {
        "schema_version": TOOL_ENVELOPE_SCHEMA_VERSION,
        "status": "error",
        "operation_id": None,
        "data": None,
        "error": {
            "code": code,
            "message": message[:MAX_ERROR_MESSAGE_CHARS],
            "retryable": retryable,
            "details": dict(details or {}),
        },
    }
