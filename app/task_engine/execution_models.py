"""Framework-agnostic execution contracts for task submission and queries.

The DTOs and business errors in this module are shared by the existing
HTTP API and the LangChain tool adapter.  They never import FastAPI,
LangChain or Gradio, never start a Worker, and never propagate raw
``sqlite3.Row`` objects to callers.

Field meanings follow the task-level tools design (v0.2) §6 and §7:
``AccessContext``/``SubmissionContext`` are trusted host inputs, requests
are validated strictly (no bool/str/0/negatives), and ``operation_id``
is a persisted logical operation ID stable across replays.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.task_engine.models import CreateJob, JobStatus

# ---------------------------------------------------------------------------
# Stable business error codes (design §6.4).
# ---------------------------------------------------------------------------

ERROR_INVALID_ARGUMENT = "INVALID_ARGUMENT"
ERROR_SCOPE_NOT_FOUND = "SCOPE_NOT_FOUND"
ERROR_SCOPE_DENIED = "SCOPE_DENIED"
ERROR_SOURCE_MISSING = "SOURCE_MISSING"
ERROR_JOB_NOT_FOUND = "JOB_NOT_FOUND"
ERROR_ACTIVE_JOB_CONFLICT = "ACTIVE_JOB_CONFLICT"
ERROR_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
ERROR_CONFIG_UNAVAILABLE = "CONFIG_UNAVAILABLE"
ERROR_DATABASE_BUSY = "DATABASE_BUSY"
ERROR_STORAGE_INTEGRITY_ERROR = "STORAGE_INTEGRITY_ERROR"
ERROR_RESULT_UNAVAILABLE = "RESULT_UNAVAILABLE"
ERROR_RESULT_INTEGRITY_ERROR = "RESULT_INTEGRITY_ERROR"
ERROR_RESULT_TOO_LARGE = "RESULT_TOO_LARGE"
ERROR_INTERNAL_ERROR = "INTERNAL_ERROR"

EXECUTION_ERROR_CODES: frozenset[str] = frozenset(
    {
        ERROR_INVALID_ARGUMENT,
        ERROR_SCOPE_NOT_FOUND,
        ERROR_SCOPE_DENIED,
        ERROR_SOURCE_MISSING,
        ERROR_JOB_NOT_FOUND,
        ERROR_ACTIVE_JOB_CONFLICT,
        ERROR_IDEMPOTENCY_CONFLICT,
        ERROR_CONFIG_UNAVAILABLE,
        ERROR_DATABASE_BUSY,
        ERROR_STORAGE_INTEGRITY_ERROR,
        ERROR_RESULT_UNAVAILABLE,
        ERROR_RESULT_INTEGRITY_ERROR,
        ERROR_RESULT_TOO_LARGE,
        ERROR_INTERNAL_ERROR,
    }
)

# Error text returned to tools/HTTP must stay bounded and scrubbed.
MAX_ERROR_MESSAGE_CHARS = 4096


def sanitize_error_message(message: str, limit: int = MAX_ERROR_MESSAGE_CHARS) -> str:
    """Return a bounded single-line message safe to expose to callers."""
    text = " ".join(str(message).split())
    if len(text) > limit:
        text = f"[message truncated] {text[-limit:]}"
    return text


class ExecutionError(Exception):
    """Business error with a stable machine-readable code.

    ``message`` is bounded/sanitized on construction so no caller can
    leak unbounded stack/config text through the error envelope.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = sanitize_error_message(message)
        self.retryable = bool(retryable)
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": dict(self.details),
        }

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.message}"


class StaleResultError(Exception):
    """Internal: a materialize result committed against an older generation.

    This is NOT a media failure and must never be classified through
    ``classify_error``; the worker treats it as "end this outdated
    execution" without touching the current generation's failure state.
    """

    def __init__(
        self,
        stage_id: str,
        expected_generation: int,
        actual_generation: int,
    ) -> None:
        super().__init__(
            f"stale result for stage {stage_id!r}: expected generation "
            f"{expected_generation}, current generation {actual_generation}"
        )
        self.stage_id = stage_id
        self.expected_generation = expected_generation
        self.actual_generation = actual_generation


# ---------------------------------------------------------------------------
# Trusted host context (never model-visible).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AccessContext:
    """Current authorization for one tool/API call."""

    namespace: str
    allowed_scope_ids: frozenset[str]


@dataclass(frozen=True)
class SubmissionContext:
    """Submission binding: current access plus the durable request key."""

    access: AccessContext
    request_key: str
    scope_revision: int | None = None


@dataclass(frozen=True)
class JobReference:
    """Current, model-safe identity and state of one authorized submission."""

    job_id: str
    operation_id: str
    scope_id: str
    scope_revision: int
    job_status: str
    updated_at: str


# ---------------------------------------------------------------------------
# Requests and results.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StartCollectionRequest:
    scope_id: str
    max_videos: int | None = None
    max_output_per_video: int | None = None


@dataclass(frozen=True)
class LegacySubmissionRequest:
    """Legacy HTTP API submission: no idempotency context."""

    directory: str
    config_json: dict[str, Any]
    video_paths: list[str] | None
    limit: int
    extensions: str


@dataclass(frozen=True)
class ScopeSnapshot:
    """Immutable registered execution scope.

    ``base_config`` holds the host-frozen business configuration
    including explicit work/export directories; it is deep-copied on
    registration and load so the frozen shell cannot be mutated in place.
    """

    namespace: str
    scope_id: str
    scope_revision: int
    directory: str
    video_paths: tuple[str, ...]
    extensions: tuple[str, ...]
    base_config: dict[str, Any]
    max_output_per_video: int
    scope_digest: str = ""


@dataclass(frozen=True)
class PreparedJob:
    command: CreateJob
    config_hash: str


@dataclass(frozen=True)
class PreparedSubmission:
    """Persisted dedup payload for one logical submission.

    ``request_key`` always comes from the trusted host; this type never
    generates a random one on its own.
    """

    namespace: str
    request_key: str
    scope_id: str
    scope_revision: int
    scope_digest: str
    request_digest: str
    normalized_request_json: str


@dataclass(frozen=True)
class SubmissionResult:
    job_id: str
    operation_id: str | None
    job_status: JobStatus
    reused: bool
    selected_video_count: int
    config_hash: str


@dataclass(frozen=True)
class PreparedVideo:
    path: str
    fingerprint: str


# ---------------------------------------------------------------------------
# Status and result query views (design §6.2 / §6.3).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobProgress:
    job_initialized: bool
    known_stage_count: int
    succeeded_stage_count: int


@dataclass(frozen=True)
class StageStatusSummary:
    stage_id: str
    video_id: str
    stage_name: str
    clip_id: str | None
    status: str
    attempt_count: int
    error_message: str | None = None


@dataclass(frozen=True)
class JobStatusView:
    job_id: str
    job_status: str
    created_at: str
    updated_at: str
    video_count: int
    known_stage_count: int
    stage_status_counts: dict[str, int]
    current_stage: str | None
    issues: tuple[str, ...]
    initialization_error: ExecutionError | None
    progress: JobProgress
    details: tuple[StageStatusSummary, ...] = ()
    detail_total: int = 0
    detail_limit: int = 20
    detail_offset: int = 0


@dataclass(frozen=True)
class ResultItem:
    video_id: str
    clip_id: str
    candidate_id: str | None
    analysis_record_id: str | None
    start_ts: float
    end_ts: float
    file_path: str
    sha256: str
    size_bytes: int | None
    file_available: bool
    integrity: str


@dataclass(frozen=True)
class ResultPage:
    job_id: str
    job_status: str
    results_complete: bool
    total: int
    items: tuple[ResultItem, ...]
    issues: tuple[dict[str, Any], ...]
    result_snapshot_id: str
    next_offset: int | None
    limit: int
    offset: int
