"""LangChain adapter for the three task-level tools (optional group).

``build_task_tools`` lazily imports ``langchain-core``; importing this
module never does.  Each call opens and closes its own SQLite connection
in the executing thread — sync and async share the same business path
via ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Mapping

from app.agent.tool_context import MissingToolContextError, ToolContext
from app.agent.tool_models import (
    JobResultsInput,
    JobStatusInput,
    StartCollectionInput,
    error_envelope,
    ok_envelope,
)
from app.task_engine.execution_models import (
    ERROR_CONFIG_UNAVAILABLE,
    ERROR_DATABASE_BUSY,
    ERROR_INTERNAL_ERROR,
    ERROR_INVALID_ARGUMENT,
    ExecutionError,
    StartCollectionRequest,
)
from app.task_engine.execution_service import TaskExecutionService
from app.task_engine.repository import TaskRepository

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

INSTALL_HINT = "uv sync --group agent"

_START_DESCRIPTION = (
    "Submit a GIF collection job for a host-registered source scope. "
    "Returns the persisted job id; execution happens asynchronously on "
    "the task worker."
)
_STATUS_DESCRIPTION = (
    "Query the current execution status, stage statistics and issues of "
    "a previously submitted job."
)
_RESULTS_DESCRIPTION = (
    "Query the officially published GIF results of a previously "
    "submitted job, including integrity and media availability."
)

# Job statuses that mean the submission is queued or executing.
_ACTIVE_JOB_STATUSES = frozenset(
    {"pending", "leased", "running", "retry_wait", "needs_attention"}
)


def build_task_tools(
    connection_factory: Callable[[], sqlite3.Connection],
    context_provider: Callable[[Mapping[str, Any]], ToolContext],
) -> list:
    """Build the three real LangChain tool objects.

    Requires ``langchain-core`` (``uv sync --group agent``).  The
    context provider receives the tool input mapping and MUST resolve
    the trusted per-call context without consulting model arguments as
    an authorization source.
    """
    try:
        from langchain_core.tools import StructuredTool
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "langchain-core is required to build the task tools. "
            f"Install with: {INSTALL_HINT}"
        ) from exc

    def _start_sync(scope_id, max_videos=None, max_output_per_video=None):
        return _invoke_start_collection(
            connection_factory,
            context_provider,
            {
                "scope_id": scope_id,
                "max_videos": max_videos,
                "max_output_per_video": max_output_per_video,
            },
        )

    async def _start_async(scope_id, max_videos=None, max_output_per_video=None):
        return await asyncio.to_thread(
            _invoke_start_collection,
            connection_factory,
            context_provider,
            {
                "scope_id": scope_id,
                "max_videos": max_videos,
                "max_output_per_video": max_output_per_video,
            },
        )

    def _status_sync(job_id, detail_limit=20, detail_offset=0):
        return _invoke_get_job_status(
            connection_factory,
            context_provider,
            {
                "job_id": job_id,
                "detail_limit": detail_limit,
                "detail_offset": detail_offset,
            },
        )

    async def _status_async(job_id, detail_limit=20, detail_offset=0):
        return await asyncio.to_thread(
            _invoke_get_job_status,
            connection_factory,
            context_provider,
            {
                "job_id": job_id,
                "detail_limit": detail_limit,
                "detail_offset": detail_offset,
            },
        )

    def _results_sync(job_id, limit=20, offset=0):
        return _invoke_get_job_results(
            connection_factory,
            context_provider,
            {"job_id": job_id, "limit": limit, "offset": offset},
        )

    async def _results_async(job_id, limit=20, offset=0):
        return await asyncio.to_thread(
            _invoke_get_job_results,
            connection_factory,
            context_provider,
            {"job_id": job_id, "limit": limit, "offset": offset},
        )

    def _schema_error_handler(error: Exception) -> dict:
        """Convert boundary schema failures into the unified envelope."""
        return _schema_error_envelope(error)

    start_tool = StructuredTool.from_function(
        func=_start_sync,
        coroutine=_start_async,
        name="start_collection",
        description=_START_DESCRIPTION,
        args_schema=StartCollectionInput,
        handle_tool_error=_schema_error_handler,
        handle_validation_error=_schema_error_handler,
    )
    status_tool = StructuredTool.from_function(
        func=_status_sync,
        coroutine=_status_async,
        name="get_job_status",
        description=_STATUS_DESCRIPTION,
        args_schema=JobStatusInput,
        handle_tool_error=_schema_error_handler,
        handle_validation_error=_schema_error_handler,
    )
    results_tool = StructuredTool.from_function(
        func=_results_sync,
        coroutine=_results_async,
        name="get_job_results",
        description=_RESULTS_DESCRIPTION,
        args_schema=JobResultsInput,
        handle_tool_error=_schema_error_handler,
        handle_validation_error=_schema_error_handler,
    )
    return [start_tool, status_tool, results_tool]


def _schema_error_envelope(exc: Exception) -> dict:
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(p) for p in first.get("loc", ()) or ())
        message = f"invalid tool arguments: {loc or 'input'} {first.get('msg', '')}"
        return error_envelope(
            ERROR_INVALID_ARGUMENT, message, details={"field": loc or None}
        )
    return error_envelope(ERROR_INVALID_ARGUMENT, str(exc))


def _invoke_start_collection(connection_factory, context_provider, tool_input):
    validated, error = _validate_input(StartCollectionInput, tool_input)
    if error is not None:
        return error
    request = StartCollectionRequest(
        scope_id=validated.scope_id,
        max_videos=validated.max_videos,
        max_output_per_video=validated.max_output_per_video,
    )

    def _action(service, context):
        if context.submission is None:
            # Submitting needs the durable request key binding; the read
            # tools work with a read-only authorization context.
            return error_envelope(
                ERROR_INVALID_ARGUMENT,
                "submission context is required to start a collection",
            )
        try:
            result = service.start_collection(request, context.submission)
        except (RuntimeError, ValueError) as exc:
            # Configuration preparation failures (endpoint resolution,
            # config freezing) surface as CONFIG_UNAVAILABLE instead of a
            # raw exception escaping the tool boundary.
            raise ExecutionError(
                ERROR_CONFIG_UNAVAILABLE,
                f"configuration unavailable: {exc}",
            ) from exc
        data = {
            "job_id": result.job_id,
            "job_status": result.job_status,
            "reused": result.reused,
            "selected_video_count": result.selected_video_count,
            "config_hash": result.config_hash,
        }
        if result.job_status in _ACTIVE_JOB_STATUSES:
            return {
                "schema_version": 1,
                "status": "pending",
                "operation_id": result.operation_id,
                "data": data,
                "error": None,
            }
        return ok_envelope(data, operation_id=result.operation_id)

    return _run_with_context(
        connection_factory, context_provider, tool_input, _action
    )


def _invoke_get_job_status(connection_factory, context_provider, tool_input):
    validated, error = _validate_input(JobStatusInput, tool_input)
    if error is not None:
        return error

    def _action(service, context):
        view = service.get_job_status(
            validated.job_id,
            context.access,
            detail_limit=validated.detail_limit,
            detail_offset=validated.detail_offset,
        )
        operation_id = service.get_job_operation_id(validated.job_id, context.access)
        return ok_envelope(_status_data(view), operation_id=operation_id)

    return _run_with_context(
        connection_factory, context_provider, tool_input, _action
    )


def _invoke_get_job_results(connection_factory, context_provider, tool_input):
    validated, error = _validate_input(JobResultsInput, tool_input)
    if error is not None:
        return error

    def _action(service, context):
        page = service.get_job_results(
            validated.job_id,
            context.access,
            limit=validated.limit,
            offset=validated.offset,
        )
        operation_id = service.get_job_operation_id(validated.job_id, context.access)
        return ok_envelope(_results_data(page), operation_id=operation_id)

    return _run_with_context(
        connection_factory, context_provider, tool_input, _action
    )


def _validate_input(schema, tool_input):
    from pydantic import ValidationError

    try:
        return schema(**tool_input), None
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(p) for p in first.get("loc", ()) or ())
        message = f"invalid tool arguments: {loc or 'input'} {first.get('msg', '')}"
        return None, error_envelope(
            ERROR_INVALID_ARGUMENT, message, details={"field": loc or None}
        )


def _run_with_context(connection_factory, context_provider, tool_input, action):
    """Run one tool call inside the complete error boundary.

    Every failure mode — context resolution, connection creation,
    repository/service execution and close — is converted into the
    unified JSON-serializable envelope; no raw exception escapes the
    tool.  Only ``start_collection`` requires a submission binding;
    the read tools need just the current authorization.
    """
    try:
        context = context_provider(tool_input)
    except MissingToolContextError as exc:
        return error_envelope(ERROR_INVALID_ARGUMENT, str(exc))
    if not isinstance(context, ToolContext):
        return error_envelope(
            ERROR_INVALID_ARGUMENT,
            "tool context provider did not return a ToolContext",
        )
    try:
        conn = connection_factory()
    except sqlite3.Error as exc:
        return _database_error_envelope(exc)
    except ExecutionError as exc:
        return _execution_error_envelope(exc)
    except Exception:
        return error_envelope(
            ERROR_INTERNAL_ERROR,
            "internal error while opening the task database",
        )
    try:
        repo = TaskRepository(conn)
        service = TaskExecutionService(repo)
        try:
            return action(service, context)
        except ExecutionError as exc:
            return _execution_error_envelope(exc)
        except sqlite3.Error as exc:
            return _database_error_envelope(exc)
        except Exception:
            return error_envelope(
                ERROR_INTERNAL_ERROR, "internal task engine error"
            )
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _execution_error_envelope(exc: ExecutionError) -> dict:
    return error_envelope(
        exc.code, exc.message, retryable=exc.retryable, details=exc.details
    )


def _database_error_envelope(exc: sqlite3.Error) -> dict:
    message = str(exc).lower()
    if "busy" in message or "locked" in message:
        return error_envelope(
            ERROR_DATABASE_BUSY,
            "task database is busy; retry shortly",
            retryable=True,
        )
    return error_envelope(ERROR_INTERNAL_ERROR, "internal database error")


def _status_data(view) -> dict:
    return {
        "job_id": view.job_id,
        "job_status": view.job_status,
        "created_at": view.created_at,
        "updated_at": view.updated_at,
        "video_count": view.video_count,
        "known_stage_count": view.known_stage_count,
        "stage_status_counts": dict(view.stage_status_counts),
        "current_stage": view.current_stage,
        "issues": list(view.issues),
        "initialization_error": (
            view.initialization_error.to_dict()
            if view.initialization_error is not None
            else None
        ),
        "progress": {
            "job_initialized": view.progress.job_initialized,
            "known_stage_count": view.progress.known_stage_count,
            "succeeded_stage_count": view.progress.succeeded_stage_count,
        },
        "details": [
            {
                "stage_id": d.stage_id,
                "video_id": d.video_id,
                "stage_name": d.stage_name,
                "clip_id": d.clip_id,
                "status": d.status,
                "attempt_count": d.attempt_count,
                "error_message": d.error_message,
            }
            for d in view.details
        ],
        "detail_total": view.detail_total,
        "detail_limit": view.detail_limit,
        "detail_offset": view.detail_offset,
    }


def _results_data(page) -> dict:
    return {
        "job_id": page.job_id,
        "job_status": page.job_status,
        "results_complete": page.results_complete,
        "total": page.total,
        "items": [
            {
                "video_id": item.video_id,
                "clip_id": item.clip_id,
                "candidate_id": item.candidate_id,
                "analysis_record_id": item.analysis_record_id,
                "start_ts": item.start_ts,
                "end_ts": item.end_ts,
                "file_path": item.file_path,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
                "file_available": item.file_available,
                "integrity": item.integrity,
            }
            for item in page.items
        ],
        "issues": [dict(issue) for issue in page.issues],
        "result_snapshot_id": page.result_snapshot_id,
        "next_offset": page.next_offset,
        "limit": page.limit,
        "offset": page.offset,
    }
