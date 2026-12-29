"""Framework-agnostic task execution service.

Shared submission/query entry point for the HTTP API and the LangChain
task tools.  The service holds no database connection lifecycle of its
own — callers pass a request-scoped ``TaskRepository``.  It never
imports FastAPI, LangChain or Gradio and never starts a Worker.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.task_engine.execution_config import build_business_config, prepare_job
from app.task_engine.execution_models import (
    ERROR_ACTIVE_JOB_CONFLICT,
    ERROR_DATABASE_BUSY,
    ERROR_IDEMPOTENCY_CONFLICT,
    ERROR_INTERNAL_ERROR,
    ERROR_INVALID_ARGUMENT,
    ERROR_JOB_NOT_FOUND,
    ERROR_SCOPE_DENIED,
    ERROR_SCOPE_NOT_FOUND,
    ERROR_STORAGE_INTEGRITY_ERROR,
    AccessContext,
    ExecutionError,
    JobReference,
    JobStatusView,
    LegacySubmissionRequest,
    PreparedSubmission,
    ResultPage,
    ScopeSnapshot,
    StartCollectionRequest,
    SubmissionContext,
    SubmissionResult,
)
from app.task_engine.execution_scopes import load_scope
from app.task_engine.fingerprints import canonical_hash, canonical_json
from app.task_engine.fingerprints import config_hash_from_json as _config_hash
from app.task_engine.models import CreateJob, JobRecord
from app.task_engine.repository import (
    ActiveJobConflictError,
    TaskEngineError,
    TaskRepository,
)

INPUT_CONTRACT_VERSION = 1

_MAX_REQUEST_KEY_CHARS = 200


class TaskExecutionService:
    """Submits and queries tasks against a caller-provided repository."""

    def __init__(self, repo: TaskRepository) -> None:
        self._repo = repo

    def authorized_scope(
        self, scope_id: str, access: AccessContext, revision: int | None = None
    ) -> ScopeSnapshot:
        if scope_id not in access.allowed_scope_ids:
            raise ExecutionError(ERROR_SCOPE_DENIED, "scope is not authorized for this namespace")
        return load_scope(self._repo, access.namespace, scope_id, revision)

    # ------------------------------------------------------------------
    # Legacy HTTP API submission (no idempotency context).
    # ------------------------------------------------------------------

    def create_legacy(
        self, request: LegacySubmissionRequest, base_config: dict[str, Any]
    ) -> JobRecord:
        """Legacy creation path: same semantics as the historical route.

        Config-load fallback and directory resolution stay with the HTTP
        caller; this method only performs the shared config preparation
        and atomic submission.
        """
        config = build_business_config(
            base_config,
            request.config_json,
            video_paths=request.video_paths,
            limit=request.limit,
            extensions=request.extensions,
        )
        config_json = json.dumps(config)
        prepared = prepare_job(
            CreateJob(
                directory=request.directory,
                config_json=config_json,
                limit=request.limit,
                extensions=request.extensions,
            )
        )
        try:
            result = self._repo.submit_prepared_job(prepared, submission=None)
        except sqlite3.Error as exc:
            raise _map_sqlite_error(exc) from exc
        return JobRecord(
            job_id=result.job_id,
            directory=request.directory,
            status=result.job_status,
        )

    # ------------------------------------------------------------------
    # Tool submission with durable idempotency.
    # ------------------------------------------------------------------

    def start_collection(
        self, request: StartCollectionRequest, context: SubmissionContext
    ) -> SubmissionResult:
        access = context.access
        _validate_namespace(access.namespace)
        _validate_request_key(context.request_key)
        _validate_optional_positive(request.max_videos, "max_videos")
        _validate_optional_positive(
            request.max_output_per_video, "max_output_per_video"
        )

        scope_id = request.scope_id
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ExecutionError(
                ERROR_INVALID_ARGUMENT, "scope_id must be a non-empty string"
            )

        # Replay fast-path: authorization first, then dedup lookup.  On a
        # hit no config loading, source-file check or endpoint resolution
        # happens at all.
        existing = self._find_request_row(access.namespace, context.request_key)
        if existing is not None:
            return self._replay(request, context, existing)

        scope = self.authorized_scope(scope_id, access, context.scope_revision)

        params = self._expand_params(scope, request)
        request_digest = self._request_digest(
            scope_id,
            scope.scope_revision,
            scope.scope_digest,
            request.max_videos,
            request.max_output_per_video,
        )
        normalized_request_json = canonical_json(
            {
                "input_contract_version": INPUT_CONTRACT_VERSION,
                "scope_id": scope_id,
                "scope_revision": scope.scope_revision,
                "max_videos": params["max_videos"],
                "max_output_per_video": params["max_output_per_video"],
                "selected_video_paths": list(params["selected_video_paths"]),
            }
        )

        # Config preparation happens strictly outside the write
        # transaction (deep merge, hashes, runtime endpoint freeze).
        overrides: dict[str, Any] = {
            "adaptive": {"max_output": params["max_output_per_video"]}
        }
        config = build_business_config(
            scope.base_config,
            overrides,
            video_paths=list(params["selected_video_paths"]),
            limit=0,
            extensions=",".join(scope.extensions),
        )
        config_json = json.dumps(config)
        prepared = prepare_job(
            CreateJob(
                directory=scope.directory,
                config_json=config_json,
                limit=0,
                extensions=",".join(scope.extensions),
            )
        )
        submission = PreparedSubmission(
            namespace=access.namespace,
            request_key=context.request_key,
            scope_id=scope.scope_id,
            scope_revision=scope.scope_revision,
            scope_digest=scope.scope_digest,
            request_digest=request_digest,
            normalized_request_json=normalized_request_json,
        )
        try:
            return self._repo.submit_prepared_job(prepared, submission)
        except ActiveJobConflictError as exc:
            raise self._conflict_error(access.namespace, access, exc) from exc
        except sqlite3.Error as exc:
            raise _map_sqlite_error(exc) from exc

    # ------------------------------------------------------------------
    # Authorized status/result queries (design §6.2/§6.3).
    # ------------------------------------------------------------------

    def get_job_status(
        self,
        job_id: str,
        access: AccessContext,
        *,
        detail_limit: int = 20,
        detail_offset: int = 0,
    ) -> JobStatusView:
        self.authorized_job(job_id, access)
        from app.task_engine.result_reader import build_status_view

        return build_status_view(
            self._repo.conn,
            job_id,
            detail_limit=detail_limit,
            detail_offset=detail_offset,
        )

    def get_job_results(
        self,
        job_id: str,
        access: AccessContext,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> ResultPage:
        self.authorized_job(job_id, access)
        from app.task_engine.result_reader import JobResultReader

        reader = JobResultReader(self._repo)
        return reader.read(job_id, limit=limit, offset=offset)

    def authorized_job(self, job_id: str, access: AccessContext) -> JobReference:
        """Authorization precedes any lookup.

        Unknown jobs, other namespaces, jobs without a tool submission
        record and revoked scopes all return the same JOB_NOT_FOUND so
        existence is never leaked.
        """
        _validate_namespace(access.namespace)
        if not isinstance(job_id, str) or not job_id.strip():
            raise ExecutionError(
                ERROR_JOB_NOT_FOUND, "job not found",
            )
        row = self._repo.conn.execute(
            """SELECT r.namespace, r.scope_id, r.scope_revision, r.operation_id,
                      j.status, j.updated_at
               FROM task_submission_requests r JOIN task_jobs j ON j.job_id=r.job_id
               WHERE r.job_id=?""",
            (job_id,),
        ).fetchone()
        if row is None:
            raise ExecutionError(ERROR_JOB_NOT_FOUND, "job not found")
        if (
            row["namespace"] != access.namespace
            or row["scope_id"] not in access.allowed_scope_ids
        ):
            raise ExecutionError(ERROR_JOB_NOT_FOUND, "job not found")
        return JobReference(job_id, row["operation_id"], row["scope_id"], row["scope_revision"],
                            row["status"], row["updated_at"])

    def get_job_operation_id(
        self, job_id: str, access: AccessContext
    ) -> str | None:
        """Return the persisted logical operation id for an authorized job."""
        return self.authorized_job(job_id, access).operation_id

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _find_request_row(
        self, namespace: str, request_key: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._repo.conn.execute(
            "SELECT job_id, operation_id, request_digest, scope_id, "
            "scope_revision, normalized_request_json "
            "FROM task_submission_requests WHERE namespace=? AND request_key=?",
            (namespace, request_key),
        ).fetchone()
        return row

    def _replay(
        self,
        request: StartCollectionRequest,
        context: SubmissionContext,
        existing: sqlite3.Row,
    ) -> SubmissionResult:
        access = context.access
        # Current authorization decides; revoked scopes never replay.
        if existing["scope_id"] not in access.allowed_scope_ids:
            raise ExecutionError(
                ERROR_SCOPE_DENIED,
                "scope is not authorized for this namespace",
            )
        if existing["scope_id"] != request.scope_id:
            raise ExecutionError(
                ERROR_IDEMPOTENCY_CONFLICT,
                "same request_key was already submitted for a different scope",
            )
        recorded_revision = int(existing["scope_revision"])
        if (
            context.scope_revision is not None
            and int(context.scope_revision) != recorded_revision
        ):
            raise ExecutionError(
                ERROR_IDEMPOTENCY_CONFLICT,
                "same request_key was already submitted with a different "
                "scope revision",
            )

        # Verify the recorded immutable snapshot; never rebuild it.
        scope = load_scope(
            self._repo,
            access.namespace,
            existing["scope_id"],
            recorded_revision,
        )
        expected_digest = self._request_digest(
            existing["scope_id"],
            recorded_revision,
            scope.scope_digest,
            request.max_videos,
            request.max_output_per_video,
        )
        if expected_digest != existing["request_digest"]:
            raise ExecutionError(
                ERROR_IDEMPOTENCY_CONFLICT,
                "same request_key was already submitted with different "
                "parameters",
            )

        job_row = self._repo.conn.execute(
            "SELECT status, config_json FROM task_jobs WHERE job_id=?",
            (existing["job_id"],),
        ).fetchone()
        if job_row is None:
            raise ExecutionError(
                ERROR_STORAGE_INTEGRITY_ERROR,
                "submission request references a missing job",
            )
        return SubmissionResult(
            job_id=existing["job_id"],
            operation_id=existing["operation_id"],
            job_status=job_row["status"],
            reused=True,
            selected_video_count=_selected_count(existing["normalized_request_json"]),
            config_hash=_config_hash(job_row["config_json"]),
        )

    def _expand_params(
        self, scope: ScopeSnapshot, request: StartCollectionRequest
    ) -> dict[str, Any]:
        videos = list(scope.video_paths)
        max_videos = request.max_videos
        if max_videos is not None and max_videos > len(videos):
            raise ExecutionError(
                ERROR_INVALID_ARGUMENT,
                "max_videos exceeds the number of videos registered in the scope",
            )
        selected = videos[: max_videos] if max_videos is not None else videos
        # Omitted max_output_per_video means the FROZEN base-config value;
        # the registered scope limit is only an upper bound for explicit
        # requests, never the default (design §5.2).
        adaptive = scope.base_config.get("adaptive") or {}
        base_max_output = adaptive.get("max_output")
        if (
            isinstance(base_max_output, int)
            and not isinstance(base_max_output, bool)
            and base_max_output >= 1
        ):
            default_output = base_max_output
        else:
            default_output = scope.max_output_per_video
        max_output = request.max_output_per_video
        if max_output is None:
            max_output = default_output
        elif max_output > scope.max_output_per_video:
            raise ExecutionError(
                ERROR_INVALID_ARGUMENT,
                "max_output_per_video exceeds the registered scope limit",
            )
        return {
            "max_videos": max_videos,
            "max_output_per_video": max_output,
            "selected_video_paths": selected,
        }

    def _request_digest(
        self,
        scope_id: str,
        scope_revision: int,
        scope_digest: str,
        max_videos: int | None,
        max_output_per_video: int | None,
    ) -> str:
        return canonical_hash(
            {
                "input_contract_version": INPUT_CONTRACT_VERSION,
                "scope_id": scope_id,
                "scope_revision": scope_revision,
                "scope_digest": scope_digest,
                "max_videos": max_videos,
                "max_output_per_video": max_output_per_video,
            }
        )

    def _conflict_error(
        self,
        namespace: str,
        access: AccessContext,
        exc: ActiveJobConflictError,
    ) -> ExecutionError:
        """Convert a repository conflict, hiding IDs invisible to the host.

        Visibility follows the FULL current authorization: the conflicting
        job must carry a tool submission record in this namespace AND its
        scope must still be in the caller's current allowed set — a
        revoked scope's job id is never leaked through conflict details.
        """
        existing_job_id: str | None = None
        if exc.existing_job_id:
            visible = self._repo.conn.execute(
                "SELECT job_id, namespace, scope_id FROM task_submission_requests "
                "WHERE job_id=? AND namespace=?",
                (exc.existing_job_id, namespace),
            ).fetchone()
            if visible is not None and (
                visible["scope_id"] in access.allowed_scope_ids
            ):
                existing_job_id = exc.existing_job_id
        details: dict[str, Any] = {}
        if existing_job_id is not None:
            details["existing_job_id"] = existing_job_id
        return ExecutionError(
            ERROR_ACTIVE_JOB_CONFLICT,
            "an active job with an overlapping scope already exists",
            details=details,
        )


def _selected_count(normalized_request_json: str) -> int:
    try:
        payload = json.loads(normalized_request_json)
        return len(payload.get("selected_video_paths") or [])
    except (json.JSONDecodeError, TypeError):
        return 0


def _validate_namespace(namespace: str) -> None:
    if not isinstance(namespace, str) or not namespace.strip():
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT, "namespace must be a non-empty string"
        )


def _validate_request_key(request_key: str) -> None:
    if (
        not isinstance(request_key, str)
        or not request_key.strip()
        or len(request_key) > _MAX_REQUEST_KEY_CHARS
    ):
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT,
            f"request_key must be a non-empty string of at most "
            f"{_MAX_REQUEST_KEY_CHARS} characters",
        )


def _validate_optional_positive(value: int | None, name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT, f"{name} must be a positive integer when provided"
        )


def _map_sqlite_error(exc: sqlite3.Error) -> ExecutionError:
    message = str(exc).lower()
    if "busy" in message or "locked" in message:
        return ExecutionError(
            ERROR_DATABASE_BUSY,
            "task database is busy; retry shortly",
            retryable=True,
        )
    return ExecutionError(ERROR_INTERNAL_ERROR, "internal database error")
