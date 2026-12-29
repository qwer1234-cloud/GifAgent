"""LangChain task tool adapter tests (real tool objects, isolated DBs)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from app.agent.tool_context import ToolContext, build_context_provider
from app.task_engine.execution_models import (
    AccessContext,
    ScopeSnapshot,
    StartCollectionRequest,
    SubmissionContext,
)
from app.task_engine.execution_scopes import register_scope
from app.task_engine.execution_service import TaskExecutionService
from app.task_engine.repository import TaskRepository
from app.task_engine.schema import connect_task_db

pytest.importorskip("langchain_core")

from app.agent.task_tools import build_task_tools  # noqa: E402


def _make_tools(tmp_path: Path, namespace: str = "ns-a", scope_id: str = "scope-1"):
    """Register a scope and build the three real tools over a factory."""
    db_path = tmp_path / f"{namespace}-{scope_id}.sqlite"

    def _factory():
        return connect_task_db(db_path)

    repo = TaskRepository(_factory())
    src = tmp_path / f"src-{namespace}-{scope_id}"
    src.mkdir(parents=True, exist_ok=True)
    videos = []
    for name in ("a.mp4", "b.mp4"):
        p = src / name
        p.write_bytes(b"fake-video-" + name.encode())
        videos.append(str(p))
    snapshot = register_scope(
        repo,
        ScopeSnapshot(
            namespace=namespace,
            scope_id=scope_id,
            scope_revision=1,
            directory=str(src),
            video_paths=tuple(videos),
            extensions=(".mp4",),
            base_config={
                "adaptive": {"max_output": 7, "clear_output_dir": True},
                "task_work_dir": str(tmp_path / "work"),
                "export_base_dir": str(tmp_path / "export"),
            },
            max_output_per_video=7,
        ),
    )
    repo.conn.close()

    access = AccessContext(
        namespace=namespace, allowed_scope_ids=frozenset({scope_id})
    )

    def _provider(tool_input):
        return ToolContext(
            access=access,
            submission=SubmissionContext(
                access=access,
                request_key=f"rk-{namespace}-{scope_id}",
            ),
        )

    tools = build_task_tools(_factory, _provider)
    return tools, snapshot, _factory


def _tool_map(tools):
    return {tool.name: tool for tool in tools}


# ---------------------------------------------------------------------------
# Schema isolation
# ---------------------------------------------------------------------------


def test_tool_schemas_hide_trusted_context():
    tools, _, _ = _make_tools(Path(__import__("tempfile").mkdtemp()))
    for tool in tools:
        schema_json = json.dumps(tool.args_schema.model_json_schema(), default=str)
        for forbidden in (
            "namespace",
            "request_key",
            "db_path",
            "config_json",
            "allowed_scope_ids",
            "connection",
        ):
            assert forbidden not in schema_json, (tool.name, forbidden)
    names = {tool.name for tool in tools}
    assert names == {"start_collection", "get_job_status", "get_job_results", "extract_clip"}


def test_schema_rejects_unknown_and_invalid_arguments(tmp_path):
    tools, snapshot, _ = _make_tools(tmp_path)
    start = _tool_map(tools)["start_collection"]
    repo = TaskRepository(connect_task_db(tmp_path / "ns-a-scope-1.sqlite"))

    result = start.invoke({"scope_id": snapshot.scope_id, "max_videos": True})
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_ARGUMENT"

    result = start.invoke({"scope_id": snapshot.scope_id, "max_videos": "3"})
    assert result["error"]["code"] == "INVALID_ARGUMENT"

    result = start.invoke({"scope_id": snapshot.scope_id, "max_videos": 0})
    assert result["error"]["code"] == "INVALID_ARGUMENT"

    result = start.invoke({"scope_id": snapshot.scope_id, "wat": 1})
    assert result["error"]["code"] == "INVALID_ARGUMENT"

    # Rejected calls never leak an operation id and never create jobs.
    assert result["operation_id"] is None
    assert repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0] == 0
    repo.conn.close()


# ---------------------------------------------------------------------------
# Real invoke behavior
# ---------------------------------------------------------------------------


def test_invoke_start_and_status_and_results(tmp_path):
    tools, snapshot, factory = _make_tools(tmp_path)
    start = _tool_map(tools)["start_collection"]
    status = _tool_map(tools)["get_job_status"]
    results = _tool_map(tools)["get_job_results"]

    first = start.invoke({"scope_id": snapshot.scope_id})
    assert first["status"] == "pending"
    assert first["operation_id"]
    job_id = first["data"]["job_id"]
    assert first["data"]["selected_video_count"] == 2

    replay = start.invoke({"scope_id": snapshot.scope_id})
    assert replay["data"]["job_id"] == job_id
    assert replay["data"]["reused"] is True
    assert replay["operation_id"] == first["operation_id"]

    view = status.invoke({"job_id": job_id})
    assert view["status"] == "ok"
    assert view["data"]["job_status"] == "pending"
    assert view["data"]["progress"]["job_initialized"] is False

    page = results.invoke({"job_id": job_id})
    assert page["status"] == "ok"
    assert page["data"]["total"] == 0  # no materialize snapshot yet

    # Unknown job -> structured JOB_NOT_FOUND, no leak.
    unknown = status.invoke({"job_id": "missing-job"})
    assert unknown["status"] == "error"
    assert unknown["error"]["code"] == "JOB_NOT_FOUND"
    assert unknown["operation_id"] is None


def test_ainvoke_uses_thread_local_connections(tmp_path):
    tools, snapshot, _ = _make_tools(tmp_path)
    start = _tool_map(tools)["start_collection"]

    async def _main():
        return await start.ainvoke({"scope_id": snapshot.scope_id})

    result = asyncio.run(_main())
    assert result["status"] == "pending"
    assert result["data"]["job_id"]

    # The event loop thread must not own the SQLite connection used.
    job_id = result["data"]["job_id"]
    repo = TaskRepository(connect_task_db(tmp_path / "ns-a-scope-1.sqlite"))
    row = repo.conn.execute(
        "SELECT job_id FROM task_jobs WHERE job_id=?", (job_id,)
    ).fetchone()
    assert row is not None
    repo.conn.close()


def test_concurrent_same_key_returns_same_operation(tmp_path):
    db_path = tmp_path / "shared.sqlite"
    repo0 = TaskRepository(connect_task_db(db_path))
    src = tmp_path / "src-shared"
    src.mkdir(parents=True, exist_ok=True)
    videos = []
    for name in ("a.mp4",):
        p = src / name
        p.write_bytes(b"fake")
        videos.append(str(p))
    register_scope(
        repo0,
        ScopeSnapshot(
            namespace="ns-a", scope_id="scope-1", scope_revision=1,
            directory=str(src), video_paths=tuple(videos),
            extensions=(".mp4",),
            base_config={
                "adaptive": {"max_output": 5, "clear_output_dir": True},
                "task_work_dir": str(tmp_path / "work"),
                "export_base_dir": str(tmp_path / "export"),
            },
            max_output_per_video=5,
        ),
    )
    repo0.conn.close()

    access = AccessContext(namespace="ns-a", allowed_scope_ids=frozenset({"scope-1"}))

    def _provider(tool_input):
        return ToolContext(
            access=access,
            submission=SubmissionContext(access=access, request_key="rk-shared"),
        )

    tools = build_task_tools(lambda: connect_task_db(db_path), _provider)
    start = _tool_map(tools)["start_collection"]

    results = {}
    errors = []
    barrier = threading.Barrier(2)

    def _worker(name):
        try:
            barrier.wait(timeout=10)
            results[name] = start.invoke({"scope_id": "scope-1"})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(n,)) for n in ("t1", "t2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert results["t1"]["data"]["job_id"] == results["t2"]["data"]["job_id"]
    assert results["t1"]["operation_id"] == results["t2"]["operation_id"]


def test_two_namespaces_do_not_cross_talk(tmp_path):
    tools_a, snap_a, _ = _make_tools(tmp_path, namespace="ns-a", scope_id="scope-a")
    tools_b, snap_b, _ = _make_tools(tmp_path, namespace="ns-b", scope_id="scope-b")
    start_a = _tool_map(tools_a)["start_collection"]
    status_a = _tool_map(tools_a)["get_job_status"]
    start_b = _tool_map(tools_b)["start_collection"]
    status_b = _tool_map(tools_b)["get_job_status"]

    res_a = start_a.invoke({"scope_id": snap_a.scope_id})
    res_b = start_b.invoke({"scope_id": snap_b.scope_id})
    assert res_a["data"]["job_id"] != res_b["data"]["job_id"]

    # Each namespace can only see its own job.
    view_a = status_a.invoke({"job_id": res_a["data"]["job_id"]})
    assert view_a["status"] == "ok"
    cross = status_b.invoke({"job_id": res_a["data"]["job_id"]})
    assert cross["status"] == "error"
    assert cross["error"]["code"] == "JOB_NOT_FOUND"
    cross_results = _tool_map(tools_b)["get_job_results"].invoke(
        {"job_id": res_a["data"]["job_id"]}
    )
    assert cross_results["error"]["code"] == "JOB_NOT_FOUND"


def test_revoked_scope_blocks_replay(tmp_path):
    tools, snapshot, factory = _make_tools(tmp_path)
    start = _tool_map(tools)["start_collection"]
    first = start.invoke({"scope_id": snapshot.scope_id})
    assert first["status"] == "pending"

    # Rebuild the tools with an empty authorization set (host revoked).
    access = AccessContext(namespace="ns-a", allowed_scope_ids=frozenset())

    def _provider(tool_input):
        return ToolContext(
            access=access,
            submission=SubmissionContext(
                access=access, request_key=f"rk-ns-a-scope-1"
            ),
        )

    revoked_tools = build_task_tools(factory, _provider)
    revoked_start = _tool_map(revoked_tools)["start_collection"]
    replay = revoked_start.invoke({"scope_id": snapshot.scope_id})
    assert replay["status"] == "error"
    assert replay["error"]["code"] == "SCOPE_DENIED"
    assert replay["operation_id"] is None

    # Queries are equally blocked.
    status = _tool_map(revoked_tools)["get_job_status"]
    blocked = status.invoke({"job_id": first["data"]["job_id"]})
    assert blocked["error"]["code"] == "JOB_NOT_FOUND"


def test_connection_factory_failures_map_to_envelopes(tmp_path):
    """Every boundary failure returns the unified envelope, never a raw
    exception from the tool."""
    tools, snapshot, _ = _make_tools(tmp_path)
    access = AccessContext(namespace="ns-a", allowed_scope_ids=frozenset({"scope-1"}))

    def _provider(tool_input):
        return ToolContext(
            access=access,
            submission=SubmissionContext(access=access, request_key="rk-x"),
        )

    def _locked_factory():
        raise sqlite3.OperationalError("database is locked")

    locked_tools = build_task_tools(_locked_factory, _provider)
    result = _tool_map(locked_tools)["start_collection"].invoke(
        {"scope_id": snapshot.scope_id}
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "DATABASE_BUSY"
    assert result["error"]["retryable"] is True
    assert result["operation_id"] is None

    def _broken_factory():
        raise RuntimeError("connection exploded")

    broken_tools = build_task_tools(_broken_factory, _provider)
    result = _tool_map(broken_tools)["get_job_status"].invoke({"job_id": "j1"})
    assert result["status"] == "error"
    assert result["error"]["code"] == "INTERNAL_ERROR"


def test_missing_submission_context_rejected(tmp_path):
    tools, snapshot, _ = _make_tools(tmp_path)
    access = AccessContext(namespace="ns-a", allowed_scope_ids=frozenset({"scope-1"}))

    def _provider(tool_input):
        # A read-only host context without a submission binding.
        return ToolContext(access=access, submission=None)

    tools = build_task_tools(
        lambda: connect_task_db(tmp_path / "ns-a-scope-1.sqlite"), _provider
    )
    result = _tool_map(tools)["start_collection"].invoke(
        {"scope_id": snapshot.scope_id}
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert "submission context" in result["error"]["message"]

    # No job was created.
    repo = TaskRepository(connect_task_db(tmp_path / "ns-a-scope-1.sqlite"))
    assert repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0] == 0
    repo.conn.close()


def test_read_only_context_can_query_without_submission(tmp_path):
    """The read tools need only the current authorization: a host context
    without a submission binding can query status and results, while
    start_collection still requires the submission binding."""
    tools, snapshot, _ = _make_tools(tmp_path)
    access = AccessContext(namespace="ns-a", allowed_scope_ids=frozenset({"scope-1"}))

    def _full_provider(tool_input):
        return ToolContext(
            access=access,
            submission=SubmissionContext(access=access, request_key="rk-ro"),
        )

    full_tools = build_task_tools(
        lambda: connect_task_db(tmp_path / "ns-a-scope-1.sqlite"), _full_provider
    )
    started = _tool_map(full_tools)["start_collection"].invoke(
        {"scope_id": snapshot.scope_id}
    )
    assert started["status"] == "pending"
    job_id = started["data"]["job_id"]

    def _read_only_provider(tool_input):
        # Read-only host context: no submission binding at all.
        return ToolContext(access=access, submission=None)

    read_tools = build_task_tools(
        lambda: connect_task_db(tmp_path / "ns-a-scope-1.sqlite"),
        _read_only_provider,
    )
    status = _tool_map(read_tools)["get_job_status"].invoke({"job_id": job_id})
    assert status["status"] == "ok"
    assert status["data"]["job_id"] == job_id

    results = _tool_map(read_tools)["get_job_results"].invoke({"job_id": job_id})
    assert results["status"] == "ok"
    assert results["data"]["total"] == 0

    # Unknown job still reports the unified not-found envelope.
    unknown = _tool_map(read_tools)["get_job_status"].invoke({"job_id": "missing"})
    assert unknown["status"] == "error"
    assert unknown["error"]["code"] == "JOB_NOT_FOUND"

    # ... but submitting still requires the submission binding.
    denied = _tool_map(read_tools)["start_collection"].invoke(
        {"scope_id": snapshot.scope_id}
    )
    assert denied["status"] == "error"
    assert denied["error"]["code"] == "INVALID_ARGUMENT"


def test_config_preparation_failure_maps_to_config_unavailable(
    tmp_path, monkeypatch
):
    tools, snapshot, _ = _make_tools(tmp_path)
    import app.task_engine.execution_config as exec_config

    def _broken_freeze(config, **kwargs):
        raise RuntimeError("endpoint resolution failed")

    monkeypatch.setattr(exec_config, "freeze_quality_runtime_config", _broken_freeze)
    result = _tool_map(tools)["start_collection"].invoke(
        {"scope_id": snapshot.scope_id}
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "CONFIG_UNAVAILABLE"
    assert result["operation_id"] is None
    assert json.loads(json.dumps(result)) == result


def test_envelopes_are_json_serializable(tmp_path):
    tools, snapshot, _ = _make_tools(tmp_path)
    start = _tool_map(tools)["start_collection"]
    status = _tool_map(tools)["get_job_status"]
    result = start.invoke({"scope_id": snapshot.scope_id})
    assert json.loads(json.dumps(result)) == result
    view = status.invoke({"job_id": result["data"]["job_id"]})
    assert json.loads(json.dumps(view)) == view
    bad = status.invoke({"job_id": "x" * 64 + "y"})
    assert json.loads(json.dumps(bad)) == bad


def test_extract_clip_access_and_input(tmp_path):
    tools, scope, factory = _make_tools(tmp_path)
    tool = _tool_map(tools)["extract_clip"]
    payload = dict(scope_id=scope.scope_id, video="a.mp4", start_s=0, end_s=2)
    for changes, expected in [
        ({"video": "../a.mp4"}, "INVALID_ARGUMENT"),
        ({"video": "unregistered.mp4"}, "INVALID_ARGUMENT"),
        ({"scope_id": "outside"}, "SCOPE_DENIED"),
        ({"start_s": 2}, "INVALID_ARGUMENT"),
        ({"start_s": True}, "INVALID_ARGUMENT"),
        ({"end_s": float("nan")}, "INVALID_ARGUMENT"),
        ({"format": "gif", "quality": 90}, "INVALID_ARGUMENT"),
    ]:
        assert tool.invoke({**payload, **changes})["error"]["code"] == expected
    access = AccessContext(namespace=scope.namespace, allowed_scope_ids=frozenset({scope.scope_id}))
    read_tools = build_task_tools(factory, build_context_provider(ToolContext(access, None)))
    assert _tool_map(read_tools)["extract_clip"].invoke(payload)["status"] == "error"
    assert not (tmp_path / "export").exists()
