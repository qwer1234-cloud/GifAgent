"""LangChain adapter for collection and clip tools (optional group).

``build_task_tools`` lazily imports ``langchain-core``; importing this
module never does.  Each call opens and closes its own SQLite connection
in the executing thread — sync and async share the same business path
via ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Mapping, TypeVar

from pydantic import BaseModel, ValidationError

from app.agent.memory import AgentMemory
from app.agent.tool_context import MissingToolContextError, ToolContext
from app.agent.tool_models import (
    ExtractClipInput,
    ForgetJobInput,
    JobResultsInput,
    JobStatusInput,
    RecallJobsInput,
    RecallPreferencesInput,
    StartCollectionInput,
    error_envelope,
    ok_envelope,
)
from app.task_engine.execution_models import (
    ERROR_CONFIG_UNAVAILABLE,
    ERROR_DATABASE_BUSY,
    ERROR_INTERNAL_ERROR,
    ERROR_INVALID_ARGUMENT,
    ERROR_SCOPE_DENIED,
    ExecutionError,
    JobStatusView,
    ResultPage,
    StartCollectionRequest,
)
from app.task_engine.execution_service import TaskExecutionService
from app.task_engine.repository import TaskRepository

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

_Args = TypeVar("_Args", bound=BaseModel)
Envelope = dict[str, Any]
Factory = Callable[[], sqlite3.Connection]
Provider = Callable[[Mapping[str, Any]], ToolContext]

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
    *,
    memory: AgentMemory | None = None,
) -> list[BaseTool]:
    """Build the collection, query and clip export tools.

    Requires ``langchain-core`` (``uv sync --group agent``).  The
    context provider receives the tool input mapping and MUST resolve
    the trusted per-call context without consulting model arguments as
    an authorization source. A host-supplied memory enables scoped recall,
    explicit forgetting and, with a separate candidate grant, suggestions.
    """
    try:
        from langchain_core.tools import StructuredTool
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "langchain-core is required to build the task tools. "
            f"Install with: {INSTALL_HINT}"
        ) from exc

    def bind(
        name: str, description: str, model: type[_Args],
        handler: Callable[[TaskExecutionService, ToolContext, _Args], Envelope],
        *, remember: bool = False,
    ) -> BaseTool:
        def invoke(**kwargs: Any) -> Envelope:
            try:
                request = model(**kwargs)
            except ValidationError as exc:
                return _schema_error_envelope(exc)
            return _run_with_context(
                connection_factory, context_provider,
                kwargs if name == "extract_clip" else request.model_dump(),
                lambda service, context: handler(service, context, request),
                memory=memory if remember else None,
            )

        async def ainvoke(**kwargs: Any) -> Envelope:
            return await asyncio.to_thread(invoke, **kwargs)

        return StructuredTool.from_function(
            func=invoke, coroutine=ainvoke, name=name, description=description,
            args_schema=model, handle_tool_error=_schema_error_envelope,
            handle_validation_error=_schema_error_envelope,
        )

    tools = [
        bind("start_collection", _START_DESCRIPTION, StartCollectionInput, _start, remember=True),
        bind("get_job_status", _STATUS_DESCRIPTION, JobStatusInput, _status, remember=True),
        bind("get_job_results", _RESULTS_DESCRIPTION, JobResultsInput, _results, remember=True),
        bind("extract_clip", "Export one known time window as GIF or animated WebP from a registered "
             "video. Returns the finished local file path and size.", ExtractClipInput, _extract),
    ]
    if memory is None:
        return tools

    def recent(service: TaskExecutionService, context: ToolContext, request: RecallJobsInput) -> Envelope:
        items = memory.recent(service, context.access, scope_id=request.scope_id, limit=request.limit)
        return ok_envelope({"jobs": items})

    def forget(service: TaskExecutionService, context: ToolContext, request: ForgetJobInput) -> Envelope:
        if context.submission is None or context.submission.access != context.access:
            return error_envelope(ERROR_SCOPE_DENIED, "forgetting requires a writable context")
        ref = service.authorized_job(request.job_id, context.access)
        return ok_envelope({"forgotten": memory.forget(context.access, ref)})

    def recommend(
        service: TaskExecutionService, context: ToolContext, request: RecallPreferencesInput,
    ) -> Envelope:
        try:
            return ok_envelope(memory.recommend(
                context.access, request.candidate_id, request.preserve_top3, request.limit))
        except LookupError:
            return error_envelope(ERROR_SCOPE_DENIED, "candidate unavailable")

    tools.extend([
        bind("recall_jobs", "Recall recently used authorized jobs with current status and last page hint. "
             "Use get_job_results for the current results.", RecallJobsInput, recent),
        bind("forget_job", "Remove one job bookmark without cancelling the task or deleting its results.",
             ForgetJobInput, forget),
    ])
    if memory.preferences is not None:
        tools.append(bind("recall_preferences", "Suggest pending clips for an authorized candidate's film "
                          "using feedback from other films. Preserve the first three by default. "
                          "Never changes ratings, exports or jobs.", RecallPreferencesInput, recommend))
    return tools


def _extract(service: TaskExecutionService, context: ToolContext, request: ExtractClipInput) -> Envelope:
    from app.pipeline.clip_export import export_clip

    if context.submission is None or context.submission.access != context.access:
        return error_envelope(ERROR_INVALID_ARGUMENT, "clip export requires a writable context")
    scope = service.authorized_scope(request.scope_id, context.access, context.submission.scope_revision)
    data = export_clip(scope, request.video, request.start_s, request.end_s, request.format, request.quality)
    return ok_envelope(data)


def _schema_error_envelope(exc: Exception) -> Envelope:
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        first: Mapping[str, Any] = errors[0] if errors else {}
        loc = ".".join(str(p) for p in first.get("loc") or ())
        message = f"invalid tool arguments: {loc or 'input'} {first.get('msg', '')}"
        return error_envelope(
            ERROR_INVALID_ARGUMENT, message, details={"field": loc or None}
        )
    return error_envelope(ERROR_INVALID_ARGUMENT, str(exc))


def _start(service: TaskExecutionService, context: ToolContext, validated: StartCollectionInput) -> Envelope:
    request = StartCollectionRequest(
        scope_id=validated.scope_id,
        max_videos=validated.max_videos,
        max_output_per_video=validated.max_output_per_video,
    )
    if context.submission is None or context.submission.access != context.access:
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


def _status(service: TaskExecutionService, context: ToolContext, validated: JobStatusInput) -> Envelope:
    view = service.get_job_status(
        validated.job_id,
        context.access,
        detail_limit=validated.detail_limit,
        detail_offset=validated.detail_offset,
    )
    operation_id = service.get_job_operation_id(validated.job_id, context.access)
    return ok_envelope(_status_data(view), operation_id=operation_id)


def _results(service: TaskExecutionService, context: ToolContext, validated: JobResultsInput) -> Envelope:
    page = service.get_job_results(
        validated.job_id,
        context.access,
        limit=validated.limit,
        offset=validated.offset,
    )
    operation_id = service.get_job_operation_id(validated.job_id, context.access)
    return ok_envelope(_results_data(page), operation_id=operation_id)


def _run_with_context(
    connection_factory: Factory, context_provider: Provider, tool_input: Mapping[str, Any],
    action: Callable[[TaskExecutionService, ToolContext], Envelope], *, memory: AgentMemory | None = None,
) -> Envelope:
    """Run one tool call inside the complete error boundary.

    Every failure mode — context resolution, connection creation,
    repository/service execution and close — is converted into the
    unified JSON-serializable envelope; no raw exception escapes the
    tool.  Write tools require a matching submission binding;
    the read tools need just the current authorization.
    """
    try:
        context = context_provider(tool_input)
    except MissingToolContextError as exc:
        return error_envelope(ERROR_INVALID_ARGUMENT, str(exc))
    except Exception:
        return error_envelope(ERROR_INTERNAL_ERROR, "could not resolve tool context")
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
            result = action(service, context)
            if (memory is not None and result["status"] in {"ok", "pending"}
                    and context.submission is not None and context.submission.access == context.access):
                try:
                    ref = service.authorized_job(result["data"]["job_id"], context.access)
                    if ref.operation_id != result["operation_id"]:
                        raise ValueError("operation changed")
                    memory.record(context.access, ref, result["data"])
                except Exception:
                    # The operation was already committed. Never retry it because
                    # the local, optional memory store was full or unavailable.
                    result["memory_warning"] = "job bookmark unavailable"
            return result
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


def _execution_error_envelope(exc: ExecutionError) -> Envelope:
    return error_envelope(
        exc.code, exc.message, retryable=exc.retryable, details=exc.details
    )


def _database_error_envelope(exc: sqlite3.Error) -> Envelope:
    message = str(exc).lower()
    if "busy" in message or "locked" in message:
        return error_envelope(
            ERROR_DATABASE_BUSY,
            "task database is busy; retry shortly",
            retryable=True,
        )
    return error_envelope(ERROR_INTERNAL_ERROR, "internal database error")


def _status_data(view: JobStatusView) -> Envelope:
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


def _results_data(page: ResultPage) -> Envelope:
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
