"""Session recovery tests using real tools and a fresh task database."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import sqlite3

import pytest

from app.agent import AgentMemory, PreferenceGrant, ToolContext
from app.agent.task_tools import build_task_tools
from app.agent.tool_context import build_context_provider
from app.task_engine.execution_models import AccessContext, SubmissionContext
from tests.agent.test_task_tools import _make_tools, _tool_map


@pytest.fixture
def host(tmp_path):
    _, scope, factory = _make_tools(tmp_path)
    access = AccessContext(scope.namespace, frozenset({scope.scope_id}))
    context = ToolContext(access, SubmissionContext(access, "keep-this-key-out-of-memory"))
    memory = AgentMemory(tmp_path / "private" / "memory.sqlite3")

    def tools(runtime=memory, ctx=context):
        return _tool_map(build_task_tools(factory, build_context_provider(ctx), memory=runtime))

    return tools, memory, context, factory


def start(tools):
    result = tools["start_collection"].invoke({"scope_id": "scope-1"})
    assert result["status"] == "pending", result
    return result


def recent(tools):
    result = tools["recall_jobs"].invoke({})
    assert result["status"] == "ok", result
    return result["data"]["jobs"]


def test_real_tools_reopen_after_restart_and_refresh_status(host):
    build, memory, ctx, factory = host
    assert not recent(build()) and not memory.path.exists()
    assert "recall_preferences" not in build()
    submitted = start(build())
    job = submitted["data"]["job_id"]
    assert start(build())["data"]["reused"] is True
    fresh = build(AgentMemory(memory.path))
    assert [item["job_id"] for item in recent(fresh)] == [job]
    with closing(factory()) as db, db:
        db.execute("UPDATE task_jobs SET status='running' WHERE job_id=?", (job,))
    result = asyncio.run(fresh["recall_jobs"].ainvoke({"limit": 1}))
    assert result["data"]["jobs"][0]["job_status"] == "running"
    assert not fresh["recall_jobs"].invoke({"scope_id": "other"})["data"]["jobs"]
    assert b"keep-this-key-out-of-memory" not in memory.path.read_bytes()
    assert str(memory.path.parent.parent).encode() not in memory.path.read_bytes()
    assert b"config_hash" not in memory.path.read_bytes()
    with closing(factory()) as db, db:
        db.execute("UPDATE task_submission_requests SET operation_id='other-op' WHERE job_id=?", (job,))
    assert not recent(fresh)


def test_revocation_read_only_and_explicit_forget(host):
    build, memory, ctx, factory = host
    job = start(build())["data"]["job_id"]
    for access in (AccessContext("ns-b", ctx.access.allowed_scope_ids), AccessContext("ns-a", frozenset())):
        denied = build(ctx=ToolContext(access, SubmissionContext(access, "other")))
        assert not recent(denied)
        assert denied["forget_job"].invoke({"job_id": job})["error"]["code"] == "JOB_NOT_FOUND"
    readonly = build(ctx=ToolContext(ctx.access, None))
    assert recent(readonly)[0]["job_id"] == job
    assert readonly["forget_job"].invoke({"job_id": job})["error"]["code"] == "SCOPE_DENIED"
    assert build()["forget_job"].invoke({"job_id": job})["data"]["forgotten"]
    assert not build()["forget_job"].invoke({"job_id": job})["data"]["forgotten"]
    assert readonly["get_job_status"].invoke({"job_id": job})["status"] == "ok"
    assert not recent(build())
    with closing(factory()) as db:
        assert db.execute("SELECT count(*) FROM task_jobs").fetchone()[0] == 1


def test_reject_mismatched_submission_context(host):
    build, memory, ctx, factory = host
    denied = replace(ctx, access=AccessContext(ctx.access.namespace, frozenset()))
    assert build(ctx=denied)["start_collection"].invoke({"scope_id": "scope-1"})["status"] == "error"
    assert not memory.path.exists()
    with closing(factory()) as db:
        assert db.execute("SELECT count(*) FROM task_jobs").fetchone()[0] == 0


@pytest.mark.parametrize("payload", [{"limit": True}, {"limit": 0}, {"limit": "20"},
                                      {"namespace": "x"}, {"path": "elsewhere"}, {"limit": 21}])
def test_strict_arguments_no_host_input(host, payload):
    build, memory, _, _ = host
    assert build()["recall_jobs"].invoke(payload)["error"]["code"] == "INVALID_ARGUMENT"
    assert not memory.path.exists()
    for tool in build().values():
        schema = json.dumps(tool.args_schema.model_json_schema())
        assert not any(k in schema for k in ["namespace", "request_key", "candidate_ids", "db_path"])


def test_time_to_live_and_disabled_mode(host):
    build, memory, _, _ = host
    day = 86_400_000_000_000
    start(build(None))
    assert not memory.path.exists()
    start(build(replace(memory, ttl_days=1, now_ns=lambda: 0)))
    assert recent(build(replace(memory, now_ns=lambda: day-1)))
    assert not recent(build(replace(memory, now_ns=lambda: day)))


def test_memory_failure_preserves_success_and_never_uses_another_database(host):
    build, memory, _, factory = host
    memory.path.parent.mkdir()
    with closing(sqlite3.connect(memory.path)) as db, db:
        db.execute("CREATE TABLE untouched(a)")
    before = memory.path.read_bytes()
    result = start(build())
    assert result["memory_warning"] == "job bookmark unavailable"
    assert memory.path.read_bytes() == before
    assert build()["recall_jobs"].invoke({})["error"]["code"] == "INTERNAL_ERROR"
    with closing(factory()) as db:
        assert db.execute("SELECT count(*) FROM task_jobs").fetchone()[0] == 1


def test_concurrent_calls_have_one_bookmark(host):
    build, memory, _, _ = host
    tools = build()
    job = start(tools)["data"]["job_id"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: tools["get_job_status"].invoke({"job_id": job}), range(8)))
    assert all(r["status"] == "ok" and not r.get("memory_warning") for r in replies)
    assert len(recent(build())) == 1


def test_grant_required_for_queries_and_all_evidence(host, tmp_path):
    from app.services.preference_schema import apply_preference_schema
    from scripts.verify.memory_fixture import populate

    build, memory, ctx, _ = host
    library = tmp_path / "other.db"
    with closing(sqlite3.connect(library)) as conn, conn:
        apply_preference_schema(conn)
        populate(conn, tmp_path / "images")
        ids = frozenset(r[0] for r in conn.execute("SELECT candidate_id FROM candidate_gifs"))
    grant = PreferenceGrant(lambda: sqlite3.connect(library.as_uri() + "?mode=ro", uri=True),
                            "ns-a", "scope-1", ids)

    def invoke(g, context=ctx, **overrides):
        tool = build(replace(memory, preferences=lambda _: g), ctx=context)["recall_preferences"]
        return asyncio.run(tool.ainvoke({"candidate_id": "memory-0-0", **overrides}))

    for g in (None, replace(grant, namespace="ns-b"), replace(grant, scope_id="wrong"),
              replace(grant, candidate_ids=frozenset())):
        assert invoke(g)["error"]["code"] == "SCOPE_DENIED"
    for key in ("namespace", "candidate_ids", "path", "scope_id", "allowed"):
        assert invoke(grant, **{key: "injected"})["error"]["code"] == "INVALID_ARGUMENT"
    assert invoke(grant, preserve_top3="false")["error"]["code"] == "INVALID_ARGUMENT"
    allowed = ids - {"memory-0-1", "memory-1-1", "memory-1-2", "memory-1-0"}
    result = invoke(replace(grant, candidate_ids=allowed), preserve_top3=False)
    assert result["data"]["total"] == 4 and result["data"]["history_size"] == 9
    assert result["data"]["suggestions"][0]["candidate_id"] == "memory-0-2"
    assert len(result["data"]["suggestions"][0]["evidence"]) == 3
    assert all(k not in json.dumps(result) for k in ids - allowed)
    assert str(library.parent) not in json.dumps(result)
    assert not memory.path.exists()
    assert len(invoke(grant, limit=1)["data"]["suggestions"]) == 1
    assert invoke(grant)["data"]["preserved"] == 3
