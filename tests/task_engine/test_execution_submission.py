"""Task-level tools: shared config, atomic idempotent submission and
cross-entry overlap tests.  All databases and media are temporary.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from app.task_engine.execution_models import (
    ERROR_ACTIVE_JOB_CONFLICT,
    ERROR_IDEMPOTENCY_CONFLICT,
    ERROR_INVALID_ARGUMENT,
    ERROR_SCOPE_DENIED,
    ERROR_SCOPE_NOT_FOUND,
    ERROR_STORAGE_INTEGRITY_ERROR,
    AccessContext,
    ExecutionError,
    LegacySubmissionRequest,
    ScopeSnapshot,
    StartCollectionRequest,
    SubmissionContext,
)
from app.task_engine.execution_scopes import register_scope
from app.task_engine.execution_service import TaskExecutionService
from app.task_engine.repository import ActiveJobConflictError, TaskRepository
from app.task_engine.schema import connect_task_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _new_repo(tmp_path: Path, name: str = "db.sqlite") -> TaskRepository:
    return TaskRepository(connect_task_db(tmp_path / name))


def _register_scope(
    repo: TaskRepository,
    tmp_path: Path,
    *,
    namespace: str = "ns-a",
    scope_id: str = "scope-1",
    revision: int = 1,
    video_names: tuple[str, ...] = ("a.mp4", "b.mp4"),
    sub_dir: str = "",
    src_root: Path | None = None,
    max_output: int = 7,
    max_output_per_video: int | None = None,
) -> ScopeSnapshot:
    if src_root is not None:
        src = src_root
    else:
        src = tmp_path / f"src-{scope_id}-{revision}"
    if sub_dir:
        src = src / sub_dir
    src.mkdir(parents=True, exist_ok=True)
    videos: list[str] = []
    for name in video_names:
        p = src / name
        p.write_bytes(b"fake-video-" + name.encode())
        videos.append(str(p))
    base_config: dict = {
        "adaptive": {"max_output": max_output, "clear_output_dir": True},
        "task_work_dir": str(tmp_path / "work"),
        "export_base_dir": str(tmp_path / "export"),
    }
    snapshot = ScopeSnapshot(
        namespace=namespace,
        scope_id=scope_id,
        scope_revision=revision,
        directory=str(src),
        video_paths=tuple(videos),
        extensions=(".mp4",),
        base_config=base_config,
        max_output_per_video=(
            max_output_per_video if max_output_per_video is not None else max_output
        ),
    )
    return register_scope(repo, snapshot)


def _context(
    snapshot: ScopeSnapshot,
    request_key: str = "rk-1",
    allowed: tuple[str, ...] | None = None,
) -> SubmissionContext:
    allowed_ids = (
        frozenset(allowed)
        if allowed is not None
        else frozenset({snapshot.scope_id})
    )
    return SubmissionContext(
        access=AccessContext(namespace=snapshot.namespace, allowed_scope_ids=allowed_ids),
        request_key=request_key,
    )


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_idempotency_survives_terminal_and_return_loss(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    first = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert first.reused is False
    assert first.operation_id
    assert first.selected_video_count == 2
    assert first.job_status == "pending"
    assert first.config_hash

    # Simulate a lost response: same key, same params.
    replay = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert replay.job_id == first.job_id
    assert replay.operation_id == first.operation_id
    assert replay.reused is True

    # Job completed on the worker side; replay must NOT create a new job.
    repo.conn.execute(
        "UPDATE task_jobs SET status='succeeded' WHERE job_id=?", (first.job_id,)
    )
    repo.conn.commit()
    terminal = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert terminal.job_id == first.job_id
    assert terminal.job_status == "succeeded"
    assert terminal.reused is True

    counts = repo.conn.execute(
        "SELECT (SELECT COUNT(*) FROM task_jobs) AS jobs, "
        "(SELECT COUNT(*) FROM task_submission_requests) AS requests"
    ).fetchone()
    assert counts["jobs"] == 1
    assert counts["requests"] == 1


def test_concurrent_submit_one_job(tmp_path: Path) -> None:
    db_path = tmp_path / "shared.sqlite"
    results: dict[str, object] = {}
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    # Setup (DB creation, scope registration) happens single-threaded so
    # the test isolates concurrent submission only.
    setup_repo = TaskRepository(connect_task_db(db_path))
    snapshot = _register_scope(setup_repo, tmp_path)
    setup_repo.conn.close()

    def _worker(name: str) -> None:
        try:
            # Each call creates its own connection on the shared DB file
            # inside its own thread (never shared across threads).
            repo = TaskRepository(connect_task_db(db_path))
            service = TaskExecutionService(repo)
            barrier.wait(timeout=10)
            result = service.start_collection(
                StartCollectionRequest(scope_id=snapshot.scope_id),
                _context(snapshot, "rk-shared"),
            )
            results[name] = result
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
            try:
                barrier.abort()
            except Exception:
                pass

    threads = [
        threading.Thread(target=_worker, args=(name,)) for name in ("t1", "t2")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, f"worker threads failed: {errors}"

    first = results["t1"]
    second = results["t2"]
    assert first.job_id == second.job_id
    assert first.operation_id == second.operation_id

    counts_repo = TaskRepository(connect_task_db(db_path))
    counts = counts_repo.conn.execute(
        "SELECT (SELECT COUNT(*) FROM task_jobs) AS jobs, "
        "(SELECT COUNT(*) FROM task_submission_requests) AS requests"
    ).fetchone()
    assert counts["jobs"] == 1
    assert counts["requests"] == 1
    counts_repo.conn.close()


def test_replay_skips_source_config_endpoint_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    import app.task_engine.execution_config as exec_config

    calls: list[str] = []
    original = exec_config.freeze_quality_runtime_config

    def _spy(config, **kwargs):
        calls.append("freeze")
        return original(config, **kwargs)

    monkeypatch.setattr(exec_config, "freeze_quality_runtime_config", _spy)

    first = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert calls, "fresh submission must freeze runtime endpoints"

    # Remove the source media entirely: replay must not touch the disk.
    for video in snapshot.video_paths:
        Path(video).unlink()

    calls.clear()
    replay = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert replay.reused is True
    assert replay.job_id == first.job_id
    assert calls == [], "replay must short-circuit config/endpoint resolution"


def test_revoked_scope_blocks_replay(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    first = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert first.reused is False

    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id),
            _context(snapshot, "rk-1", allowed=()),
        )
    assert exc.value.code == ERROR_SCOPE_DENIED

    counts = repo.conn.execute(
        "SELECT COUNT(*) FROM task_jobs"
    ).fetchone()[0]
    assert counts == 1


def test_replay_with_explicit_other_revision_conflicts(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path, revision=1)
    service = TaskExecutionService(repo)
    first = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    assert first.reused is False

    ctx = SubmissionContext(
        access=AccessContext(
            namespace=snapshot.namespace,
            allowed_scope_ids=frozenset({snapshot.scope_id}),
        ),
        request_key="rk-1",
        scope_revision=2,
    )
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id), ctx
        )
    assert exc.value.code == ERROR_IDEMPOTENCY_CONFLICT


def test_replay_with_different_params_conflicts(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)
    service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id, max_videos=1),
            _context(snapshot, "rk-1"),
        )
    assert exc.value.code == ERROR_IDEMPOTENCY_CONFLICT


def test_new_revisions_do_not_rebind_replay(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot_v1 = _register_scope(repo, tmp_path, revision=1)
    service = TaskExecutionService(repo)
    first = service.start_collection(
        StartCollectionRequest(scope_id=snapshot_v1.scope_id),
        _context(snapshot_v1, "rk-1"),
    )

    # Register revision 2 (more videos, different limit).
    _register_scope(
        repo,
        tmp_path,
        revision=2,
        video_names=("a.mp4", "b.mp4", "c.mp4"),
        max_output=9,
    )
    replay = service.start_collection(
        StartCollectionRequest(scope_id=snapshot_v1.scope_id),
        _context(snapshot_v1, "rk-1"),
    )
    assert replay.job_id == first.job_id
    assert replay.reused is True
    assert replay.selected_video_count == 2  # recorded revision 1 scope

    # A fresh request key defaults to the max registered revision.
    fresh = service.start_collection(
        StartCollectionRequest(scope_id=snapshot_v1.scope_id),
        _context(snapshot_v1, "rk-2"),
    )
    assert fresh.selected_video_count == 3


def test_invalid_parameters_never_create_jobs(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    for kwargs in (
        {"max_videos": True},
        {"max_videos": "3"},
        {"max_videos": 0},
        {"max_videos": -1},
        {"max_output_per_video": True},
        {"max_output_per_video": 0},
        {"max_output_per_video": 99},  # exceeds registered limit
        {"max_videos": 99},  # exceeds scope file count
    ):
        with pytest.raises(ExecutionError) as exc:
            service.start_collection(
                StartCollectionRequest(scope_id=snapshot.scope_id, **kwargs),
                _context(snapshot, f"rk-{id(kwargs)}"),
            )
        assert exc.value.code == ERROR_INVALID_ARGUMENT

    # Empty request key / namespace.
    with pytest.raises(ExecutionError):
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id),
            SubmissionContext(
                access=AccessContext(namespace="ns-a", allowed_scope_ids=frozenset({"scope-1"})),
                request_key="",
            ),
        )

    assert repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0] == 0


def test_unknown_and_denied_scopes(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    # Unknown AND unauthorized scope: DENIED wins (no existence leak).
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id="nope"), _context(snapshot, "rk-1")
        )
    assert exc.value.code == ERROR_SCOPE_DENIED

    # Authorized by the host but not registered: SCOPE_NOT_FOUND.
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id="ghost-scope"),
            _context(snapshot, "rk-2", allowed=("ghost-scope",)),
        )
    assert exc.value.code == ERROR_SCOPE_NOT_FOUND

    # Registered but not in the current authorization set.
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id),
            _context(snapshot, "rk-3", allowed=("other-scope",)),
        )
    assert exc.value.code == ERROR_SCOPE_DENIED

    assert repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0] == 0


def test_request_insert_failure_rolls_back_job(tmp_path: Path, monkeypatch) -> None:
    """A failed request-record insert must roll the job insert back too."""
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    # Pre-create a request row holding a fixed operation id, then force the
    # generator onto the same value so the request INSERT violates its
    # UNIQUE constraint while the job INSERT already succeeded.
    import app.task_engine.repository as repo_mod

    conflict_op_suffix = "ffffffffffffffffffffffffffffffff"
    now = "2026-11-14T00:00:00.000+00:00"
    repo.conn.execute(
        "INSERT INTO task_jobs (job_id, directory, directory_key, config_json, "
        "job_limit, extensions, status, created_at, updated_at) "
        "VALUES ('anchor-job', 'C:/anchor', 'c:/anchor', '{}', 0, '', "
        "'succeeded', ?, ?)",
        (now, now),
    )
    repo.conn.execute(
        "INSERT INTO task_submission_requests (namespace, request_key, "
        "operation_id, request_digest, scope_id, scope_revision, "
        "normalized_request_json, input_contract_version, job_id, created_at) "
        "VALUES ('ns-a', 'rk-anchor', ?, 'dg', ?, ?, '{}', 1, 'anchor-job', ?)",
        (
            "op_" + conflict_op_suffix,
            snapshot.scope_id,
            snapshot.scope_revision,
            now,
        ),
    )
    repo.conn.commit()

    class _FixedUuid:
        hex = conflict_op_suffix

    monkeypatch.setattr(
        f"{repo_mod.__name__}.uuid.uuid4", lambda: _FixedUuid()
    )
    with pytest.raises(ExecutionError):
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id),
            _context(snapshot, "rk-rollback"),
        )
    monkeypatch.undo()

    counts = repo.conn.execute(
        "SELECT (SELECT COUNT(*) FROM task_jobs WHERE job_id != 'anchor-job') "
        "AS jobs, (SELECT COUNT(*) FROM task_submission_requests "
        "WHERE request_key != 'rk-anchor') AS requests"
    ).fetchone()
    assert counts["jobs"] == 0
    assert counts["requests"] == 0

    # A clean retry succeeds afterwards.
    result = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id),
        _context(snapshot, "rk-rollback"),
    )
    assert result.reused is False
    assert result.job_id


# ---------------------------------------------------------------------------
# Cross-entry overlap
# ---------------------------------------------------------------------------


def _legacy_submit(
    service: TaskExecutionService,
    directory: str,
    video_paths: list[str] | None,
    tmp_path: Path,
    max_output: int = 7,
) -> str:
    record = service.create_legacy(
        LegacySubmissionRequest(
            directory=directory,
            config_json={"adaptive": {"max_output": max_output}},
            video_paths=video_paths,
            limit=0,
            extensions=".mp4",
        ),
        base_config={},
    )
    return record.job_id


def test_overlap_is_symmetric_across_entry_points(tmp_path: Path) -> None:
    # api-first: full-directory legacy job blocks an overlapping tool scope.
    repo = _new_repo(tmp_path, "api-first.sqlite")
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)
    legacy_job = _legacy_submit(service, snapshot.directory, None, tmp_path)
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id),
            _context(snapshot, "rk-overlap"),
        )
    assert exc.value.code == ERROR_ACTIVE_JOB_CONFLICT
    # The conflicting legacy job has no tool submission record for this
    # namespace, so its ID must not be leaked to the tool caller.
    assert "existing_job_id" not in exc.value.details

    # tool-first: an active tool scope blocks a full-directory legacy job.
    repo2 = _new_repo(tmp_path, "tool-first.sqlite")
    snapshot2 = _register_scope(repo2, tmp_path)
    service2 = TaskExecutionService(repo2)
    tool_job = service2.start_collection(
        StartCollectionRequest(scope_id=snapshot2.scope_id),
        _context(snapshot2, "rk-tool"),
    )
    with pytest.raises(ActiveJobConflictError) as exc_info:
        _legacy_submit(service2, snapshot2.directory, None, tmp_path)
    assert exc_info.value.existing_job_id == tool_job.job_id


def test_overlap_cases_both_orders(tmp_path: Path) -> None:
    # Two tool scopes over explicit lists sharing one directory: the
    # overlapping pair must reject in both submission orders; the
    # disjoint pair must coexist in both orders.
    cases = [
        # (paths_a, paths_b, should_overlap)
        (("v1.mp4", "v2.mp4"), ("v2.mp4", "v3.mp4"), True),
        (("v1.mp4",), ("v2.mp4",), False),
    ]
    for index, (paths_a, paths_b, should_overlap) in enumerate(cases):
        for order in ("tool_a_first", "tool_b_first"):
            repo = _new_repo(tmp_path, f"case{index}-{order}.sqlite")
            shared = tmp_path / f"shared-src-{index}-{order}"
            scope_a = _register_scope(
                repo,
                tmp_path,
                scope_id=f"scope-a{index}-{order}",
                video_names=paths_a,
                src_root=shared,
            )
            scope_b = _register_scope(
                repo,
                tmp_path,
                scope_id=f"scope-b{index}-{order}",
                video_names=paths_b,
                src_root=shared,
            )
            service = TaskExecutionService(repo)
            first_ctx = _context(
                scope_a,
                f"rk-{index}-{order}-a",
                allowed=(scope_a.scope_id, scope_b.scope_id),
            )
            second_ctx = _context(
                scope_b,
                f"rk-{index}-{order}-b",
                allowed=(scope_a.scope_id, scope_b.scope_id),
            )

            first_submit = lambda: service.start_collection(  # noqa: E731
                StartCollectionRequest(scope_id=scope_a.scope_id), first_ctx
            )
            second_submit = lambda: service.start_collection(  # noqa: E731
                StartCollectionRequest(scope_id=scope_b.scope_id), second_ctx
            )
            submits = (
                (first_submit, second_submit)
                if order == "tool_a_first"
                else (second_submit, first_submit)
            )

            if should_overlap:
                submits[0]()
                with pytest.raises(ExecutionError) as exc:
                    submits[1]()
                assert exc.value.code == ERROR_ACTIVE_JOB_CONFLICT
            else:
                r1 = submits[0]()
                r2 = submits[1]()
                assert r1.job_id != r2.job_id
            assert (
                repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0]
                == (1 if should_overlap else 2)
            )


def test_legacy_api_overlap_orders(tmp_path: Path) -> None:
    """The legacy HTTP path shares the same overlap guard as tools."""
    for order in ("legacy_first", "tool_first"):
        repo = _new_repo(tmp_path, f"api-{order}.sqlite")
        snapshot = _register_scope(repo, tmp_path)
        service = TaskExecutionService(repo)
        if order == "legacy_first":
            _legacy_submit(service, snapshot.directory, None, tmp_path)
            with pytest.raises(ExecutionError) as exc:
                service.start_collection(
                    StartCollectionRequest(scope_id=snapshot.scope_id),
                    _context(snapshot, "rk-x"),
                )
            assert exc.value.code == ERROR_ACTIVE_JOB_CONFLICT
        else:
            service.start_collection(
                StartCollectionRequest(scope_id=snapshot.scope_id),
                _context(snapshot, "rk-x"),
            )
            with pytest.raises(ActiveJobConflictError):
                _legacy_submit(service, snapshot.directory, None, tmp_path)


def test_full_directory_overlaps_subset_both_ways(tmp_path: Path) -> None:
    for order in ("legacy_first", "tool_first"):
        repo = _new_repo(tmp_path, f"full-{order}.sqlite")
        snapshot = _register_scope(repo, tmp_path)
        service = TaskExecutionService(repo)
        if order == "legacy_first":
            _legacy_submit(service, snapshot.directory, None, tmp_path)
            with pytest.raises(ExecutionError) as exc:
                service.start_collection(
                    StartCollectionRequest(scope_id=snapshot.scope_id),
                    _context(snapshot, "rk-x"),
                )
            assert exc.value.code == ERROR_ACTIVE_JOB_CONFLICT
        else:
            service.start_collection(
                StartCollectionRequest(scope_id=snapshot.scope_id),
                _context(snapshot, "rk-x"),
            )
            with pytest.raises(ActiveJobConflictError):
                _legacy_submit(service, snapshot.directory, None, tmp_path)


def test_parent_child_directories_reject(tmp_path: Path) -> None:
    """Nested full-range directories overlap; nested explicit lists with
    disjoint files do not."""
    repo = _new_repo(tmp_path)
    parent_scope = _register_scope(
        repo, tmp_path, scope_id="parent", video_names=("a.mp4", "b.mp4")
    )
    # A child scope inside the parent's directory tree (nested full range).
    child_full = _register_scope(
        repo,
        tmp_path,
        scope_id="child-full",
        src_root=Path(parent_scope.directory),
        sub_dir="nested",
        video_names=("c.mp4",),
    )
    from app.task_engine.execution_scopes import scopes_overlap

    # Nested full-range directories overlap even though no file matches.
    assert (
        scopes_overlap(
            parent_scope.directory, (), child_full.directory, ()
        )
        is True
    )
    assert (
        scopes_overlap(
            child_full.directory, (), parent_scope.directory, ()
        )
        is True
    )
    # Parent full range vs an explicit file inside the subtree overlaps.
    assert (
        scopes_overlap(
            parent_scope.directory, (), child_full.directory, child_full.video_paths
        )
        is True
    )
    # Explicit disjoint lists under the same parent directory do not.
    parent_explicit = _register_scope(
        repo,
        tmp_path,
        scope_id="parent-explicit",
        src_root=Path(parent_scope.directory),
        video_names=("a.mp4", "b.mp4"),
    )
    child_explicit = _register_scope(
        repo,
        tmp_path,
        scope_id="child-explicit",
        src_root=Path(parent_scope.directory),
        sub_dir="nested",
        video_names=("c.mp4",),
    )
    assert (
        scopes_overlap(
            parent_explicit.directory,
            parent_explicit.video_paths,
            child_explicit.directory,
            child_explicit.video_paths,
        )
        is False
    )


def test_disjoint_quality_lab_jobs_both_allowed(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)
    tool = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    unrelated = snapshot.video_paths[1].replace("b.mp4", "zzz-unused.mp4")
    Path(unrelated).write_bytes(b"unrelated")
    legacy = _legacy_submit(
        service, snapshot.directory, [unrelated], tmp_path
    )
    # The legacy job targets a non-overlapping explicit list -> both jobs
    # coexist (Quality Lab single-video items keep running concurrently).
    assert tool.job_id != legacy
    assert (
        repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0] == 2
    )


def test_scope_not_found_and_corrupt_snapshot(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)

    # Corrupt the stored snapshot: fresh submissions fail with integrity
    # error and never rebuild from disk.
    conn = repo.conn
    conn.execute(
        "UPDATE task_execution_scopes SET snapshot_json=? "
        "WHERE namespace=? AND scope_id=? AND scope_revision=?",
        (
            json.dumps({"broken": True}),
            snapshot.namespace,
            snapshot.scope_id,
            snapshot.scope_revision,
        ),
    )
    conn.commit()

    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id=snapshot.scope_id),
            _context(snapshot, "rk-corrupt"),
        )
    assert exc.value.code in (
        ERROR_STORAGE_INTEGRITY_ERROR,
        ERROR_SCOPE_NOT_FOUND,
    )
    assert repo.conn.execute("SELECT COUNT(*) FROM task_jobs").fetchone()[0] == 0


def test_tool_jobs_are_uninitialized_with_contract_version(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)
    result = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    job = repo.conn.execute(
        "SELECT initialization_state FROM task_jobs WHERE job_id=?",
        (result.job_id,),
    ).fetchone()
    assert job["initialization_state"] == "uninitialized"

    request_row = repo.conn.execute(
        "SELECT input_contract_version, operation_id FROM task_submission_requests "
        "WHERE job_id=?",
        (result.job_id,),
    ).fetchone()
    assert request_row["input_contract_version"] == 1
    assert request_row["operation_id"] == result.operation_id


def test_legacy_api_creates_no_request_record(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path)
    service = TaskExecutionService(repo)
    job_id = _legacy_submit(service, snapshot.directory, None, tmp_path)
    job = repo.conn.execute(
        "SELECT initialization_state FROM task_jobs WHERE job_id=?", (job_id,)
    ).fetchone()
    assert job["initialization_state"] == "legacy"
    assert (
        repo.conn.execute("SELECT COUNT(*) FROM task_submission_requests").fetchone()[0]
        == 0
    )


# ---------------------------------------------------------------------------
# P2-6: omitted max_output_per_video takes the frozen base-config value
# ---------------------------------------------------------------------------


def test_omitted_max_output_uses_frozen_base_value(tmp_path: Path) -> None:
    # Frozen base max_output=7 while the host-registered limit is 100.
    # Two independent databases so the two submissions cannot overlap.
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(
        repo, tmp_path, max_output=7, max_output_per_video=100
    )
    service = TaskExecutionService(repo)
    result = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id), _context(snapshot, "rk-1")
    )
    config = json.loads(
        repo.conn.execute(
            "SELECT config_json FROM task_jobs WHERE job_id=?", (result.job_id,)
        ).fetchone()["config_json"]
    )
    # The default is the frozen config value, NOT the host limit.
    assert config["adaptive"]["max_output"] == 7

    repo2 = _new_repo(tmp_path, "explicit.sqlite")
    snapshot2 = _register_scope(
        repo2, tmp_path, max_output=7, max_output_per_video=100,
        scope_id="scope-explicit",
    )
    service2 = TaskExecutionService(repo2)
    explicit = service2.start_collection(
        StartCollectionRequest(
            scope_id=snapshot2.scope_id, max_output_per_video=100
        ),
        _context(snapshot2, "rk-2"),
    )
    config2 = json.loads(
        repo2.conn.execute(
            "SELECT config_json FROM task_jobs WHERE job_id=?", (explicit.job_id,)
        ).fetchone()["config_json"]
    )
    # An explicit request may go up to the registered limit.
    assert config2["adaptive"]["max_output"] == 100


# ---------------------------------------------------------------------------
# P2-7: conflict details respect the FULL current authorization
# ---------------------------------------------------------------------------


def test_conflict_response_respects_current_scope_authorization(
    tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path)
    snapshot = _register_scope(repo, tmp_path, scope_id="scope-1")
    service = TaskExecutionService(repo)
    first = service.start_collection(
        StartCollectionRequest(scope_id="scope-1"), _context(snapshot, "rk-1")
    )
    assert first.reused is False

    # An overlapping authorized scope conflicts; with scope-1 revoked the
    # conflicting job id must NOT be leaked, but with it allowed it may be.
    overlapping = _register_scope(
        repo,
        tmp_path,
        scope_id="scope-2",
        src_root=Path(snapshot.directory),
        video_names=("a.mp4",),
    )
    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id="scope-2"),
            _context(
                overlapping,
                "rk-2",
                allowed=("scope-2",),  # scope-1 revoked
            ),
        )
    assert exc.value.code == ERROR_ACTIVE_JOB_CONFLICT
    assert "existing_job_id" not in exc.value.details

    with pytest.raises(ExecutionError) as exc:
        service.start_collection(
            StartCollectionRequest(scope_id="scope-2"),
            _context(
                overlapping,
                "rk-3",
                allowed=("scope-1", "scope-2"),  # scope-1 authorized again
            ),
        )
    assert exc.value.code == ERROR_ACTIVE_JOB_CONFLICT
    assert exc.value.details.get("existing_job_id") == first.job_id
