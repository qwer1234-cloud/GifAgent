"""Strict task initialization and retry-penetration tests.

Strict (tool-submitted) jobs carry an initialization state and a frozen
video list from their submission record.  Initialization must be atomic,
must never absorb new files, must enter ``needs_attention`` on missing
media without leaving partial rows, and a retry must return the job to
``pending`` without creating stages in the same round.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from pathlib import Path

import pytest

from app.task_engine.execution_models import (
    AccessContext,
    ExecutionError,
    PreparedVideo,
    ScopeSnapshot,
    StartCollectionRequest,
    SubmissionContext,
)
from app.task_engine.execution_scopes import register_scope
from app.task_engine.execution_service import TaskExecutionService
from app.task_engine.orchestrator import advance_job, initialize_job
from app.task_engine.repository import (
    ActiveJobConflictError,
    StaleInitializationError,
    TaskRepository,
)
from app.task_engine.schema import connect_task_db
from app.task_engine.worker import TaskWorker

SOURCE_MISSING = "SOURCE_MISSING"
STORAGE_INTEGRITY_ERROR = "STORAGE_INTEGRITY_ERROR"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _register_scope_snapshot(
    repo, tmp_path, *, scope_id="scope-1", revision=1,
    video_names=("a.mp4", "b.mp4"), src_root=None,
):
    src = src_root if src_root is not None else tmp_path / f"src-{scope_id}-{revision}"
    src.mkdir(parents=True, exist_ok=True)
    videos = []
    for name in video_names:
        p = src / name
        p.write_bytes(b"fake-video-" + name.encode())
        videos.append(str(p))
    return register_scope(
        repo,
        ScopeSnapshot(
            namespace="ns-a",
            scope_id=scope_id,
            scope_revision=revision,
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


def _make_strict_job(tmp_path, *, scope_id="scope-1", video_names=("a.mp4", "b.mp4"), db_name="db.sqlite"):
    repo = TaskRepository(connect_task_db(tmp_path / db_name))
    snapshot = _register_scope_snapshot(repo, tmp_path, scope_id=scope_id, video_names=video_names)
    service = TaskExecutionService(repo)
    result = service.start_collection(
        StartCollectionRequest(scope_id=snapshot.scope_id),
        SubmissionContext(
            access=AccessContext(namespace="ns-a", allowed_scope_ids=frozenset({snapshot.scope_id})),
            request_key="rk-1",
        ),
    )
    return repo, result.job_id, snapshot


def _job_row(repo, job_id):
    return repo.conn.execute(
        "SELECT status, initialization_state, last_error_json, directory, config_json "
        "FROM task_jobs WHERE job_id=?",
        (job_id,),
    ).fetchone()


def _counts(repo, job_id):
    row = repo.conn.execute(
        "SELECT (SELECT COUNT(*) FROM task_videos WHERE job_id=?) AS videos, "
        "(SELECT COUNT(*) FROM task_stages WHERE video_id IN "
        "(SELECT video_id FROM task_videos WHERE job_id=?)) AS stages",
        (job_id, job_id),
    ).fetchone()
    return int(row["videos"]), int(row["stages"])


# ---------------------------------------------------------------------------
# Missing media -> needs_attention with SOURCE_MISSING, no partial rows
# ---------------------------------------------------------------------------


def test_missing_directory_enters_attention(tmp_path):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    shutil.rmtree(snapshot.directory)

    videos = initialize_job(repo, job_id)
    assert videos == []

    job = _job_row(repo, job_id)
    assert job["status"] == "needs_attention"
    assert job["initialization_state"] == "uninitialized"
    error = json.loads(job["last_error_json"])
    assert error["code"] == SOURCE_MISSING
    assert error["retryable"] is False
    assert len(error["details"]["missing_paths"] or []) == 2
    assert _counts(repo, job_id) == (0, 0)

    kinds = {
        r["kind"]
        for r in repo.conn.execute(
            "SELECT kind FROM task_events WHERE kind='job.initialization_failed'"
        ).fetchall()
    }
    assert "job.initialization_failed" in kinds


def test_partial_file_missing_enters_attention(tmp_path):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    missing_path = snapshot.video_paths[0]
    Path(missing_path).unlink()

    initialize_job(repo, job_id)
    job = _job_row(repo, job_id)
    assert job["status"] == "needs_attention"
    error = json.loads(job["last_error_json"])
    assert error["code"] == SOURCE_MISSING
    assert error["details"]["missing_paths"] == [missing_path]
    assert _counts(repo, job_id) == (0, 0)


def test_all_files_missing_enters_attention(tmp_path):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    for video in snapshot.video_paths:
        Path(video).unlink()

    initialize_job(repo, job_id)
    job = _job_row(repo, job_id)
    assert job["status"] == "needs_attention"
    assert _counts(repo, job_id) == (0, 0)


def test_worker_consumes_strict_missing_directory(tmp_path):
    """The worker must not skip strict jobs on missing directories."""
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    shutil.rmtree(snapshot.directory)

    worker = TaskWorker(repo, worker_id="w-strict", adapters={}, lease_seconds=10)
    assert worker.run_once() is True

    job = _job_row(repo, job_id)
    assert job["status"] == "needs_attention"
    assert job["initialization_state"] == "uninitialized"
    assert json.loads(job["last_error_json"])["code"] == SOURCE_MISSING
    assert _counts(repo, job_id) == (0, 0)


# ---------------------------------------------------------------------------
# Retry safety: pending reset, no same-round aggregation, no new files
# ---------------------------------------------------------------------------


def test_retry_returns_pending_without_same_round_success(tmp_path):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    shutil.rmtree(snapshot.directory)
    initialize_job(repo, job_id)

    repo.append_command(job_id, "retry", {})
    status = advance_job(repo, job_id)
    assert status == "pending"

    job = _job_row(repo, job_id)
    assert job["status"] == "pending"
    assert job["initialization_state"] == "uninitialized"
    assert _counts(repo, job_id) == (0, 0)


def test_retry_rechecks_frozen_list_and_fingerprints(tmp_path, monkeypatch):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    source_dir = Path(snapshot.directory)
    shutil.rmtree(source_dir)
    initialize_job(repo, job_id)

    repo.append_command(job_id, "retry", {})
    advance_job(repo, job_id)

    # Restore the original two files and plant one NEW file that must not
    # be absorbed into the frozen list.
    source_dir.mkdir(parents=True, exist_ok=True)
    for video in snapshot.video_paths:
        Path(video).write_bytes(b"restored-" + Path(video).name.encode())
    new_file = source_dir / "c.mp4"
    new_file.write_bytes(b"newcomer")

    import app.task_engine.orchestrator as orch

    fingerprint_calls = []
    original_fingerprint = orch.fingerprint_video

    def _spy(path, *args, **kwargs):
        fingerprint_calls.append(str(path))
        return original_fingerprint(path, *args, **kwargs)

    monkeypatch.setattr(orch, "fingerprint_video", _spy)

    videos = initialize_job(repo, job_id)
    assert sorted(videos) == sorted(snapshot.video_paths)
    assert set(fingerprint_calls) == set(snapshot.video_paths)
    assert _counts(repo, job_id) == (2, 2)

    job = _job_row(repo, job_id)
    assert job["status"] == "running"
    assert job["initialization_state"] == "complete"
    assert job["last_error_json"] is None
    # The newcomer must not have been absorbed.
    rows = repo.conn.execute(
        "SELECT path FROM task_videos WHERE job_id=?", (job_id,)
    ).fetchall()
    assert set(r["path"] for r in rows) == set(snapshot.video_paths)


def test_init_is_atomic(tmp_path, monkeypatch):
    repo, job_id, snapshot = _make_strict_job(tmp_path)

    import app.task_engine.repository as repo_mod

    # First two uuids are fresh; the third collides with a pre-created
    # video row, so the batch insert fails midway and must roll back.
    pre_created = uuid.uuid4().hex
    repo.conn.execute(
        "INSERT INTO task_videos (video_id, job_id, path, fingerprint, status, "
        "created_at, updated_at) VALUES (?, ?, 'C:/ghost.mp4', 'fp', 'pending', "
        "datetime('now'), datetime('now'))",
        (pre_created, job_id),
    )
    repo.conn.commit()
    counter = {"n": 0}

    class _SeqUuid:
        def __init__(self, value):
            self.hex = value

    def _fake_uuid4():
        counter["n"] += 1
        if counter["n"] <= 2:
            return _SeqUuid(uuid.uuid4().hex)
        return _SeqUuid(pre_created)

    monkeypatch.setattr(
        "app.task_engine.repository.uuid.uuid4", _fake_uuid4
    )
    with pytest.raises(sqlite3.IntegrityError):
        initialize_job(repo, job_id)
    monkeypatch.undo()

    # Nothing partial survived the rollback (only the pre-created collision
    # row exists); the job stays retryable.
    leftover = repo.conn.execute(
        "SELECT COUNT(*) FROM task_videos WHERE job_id=? AND path != 'C:/ghost.mp4'",
        (job_id,),
    ).fetchone()[0]
    assert leftover == 0
    assert _counts(repo, job_id) == (1, 0)  # only the ghost collision row
    job = _job_row(repo, job_id)
    assert job["status"] == "pending"
    assert job["initialization_state"] == "uninitialized"


def test_reactivation_respects_overlap(tmp_path):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    shutil.rmtree(snapshot.directory)
    initialize_job(repo, job_id)

    # Cancel the attention job, then let an overlapping active job appear.
    repo.append_command(job_id, "cancel", {})
    assert advance_job(repo, job_id) == "cancelled"

    overlapping_scope = _register_scope_snapshot(
        repo,
        tmp_path,
        scope_id="scope-2",
        src_root=Path(snapshot.directory),
        video_names=("a.mp4",),
    )
    service = TaskExecutionService(repo)
    overlapping = service.start_collection(
        StartCollectionRequest(scope_id=overlapping_scope.scope_id),
        SubmissionContext(
            access=AccessContext(
                namespace="ns-a",
                allowed_scope_ids=frozenset({"scope-1", "scope-2"}),
            ),
            request_key="rk-2",
        ),
    )
    assert overlapping.reused is False

    # Retry the cancelled job: the shared overlap guard must reject the
    # reactivation, fail the command, and leave job/stage state untouched.
    repo.append_command(job_id, "retry", {})
    advance_job(repo, job_id)

    job = _job_row(repo, job_id)
    assert job["status"] == "cancelled"
    assert _counts(repo, job_id) == (0, 0)
    command = repo.conn.execute(
        "SELECT status FROM task_commands WHERE job_id=? AND kind='retry' "
        "ORDER BY created_at DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    assert command["status"] == "failed"
    kinds = {
        r["kind"]
        for r in repo.conn.execute(
            "SELECT kind FROM task_events WHERE kind='job.retry_conflict'"
        ).fetchall()
    }
    assert "job.retry_conflict" in kinds


def test_late_initialization_observation_cannot_overwrite_cancel_or_success(tmp_path):
    """Both write-back paths apply only to pending+uninitialized jobs."""
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    shutil.rmtree(snapshot.directory)
    initialize_job(repo, job_id)  # needs_attention + uninitialized

    repo.append_command(job_id, "cancel", {})
    assert advance_job(repo, job_id) == "cancelled"

    # A late error observation must not touch the cancelled job.
    repo.record_initialization_error(
        job_id,
        ExecutionError(
            SOURCE_MISSING, "late observation", details={"missing_paths": ["x"]}
        ),
    )
    job = _job_row(repo, job_id)
    assert job["status"] == "cancelled"

    # A late success commit must fail loudly instead of overwriting.
    videos = tuple(PreparedVideo(path=p, fingerprint="fp") for p in snapshot.video_paths)
    digest = _request_digest(repo, job_id)
    with pytest.raises(StaleInitializationError):
        repo.commit_strict_initialization(job_id, digest, videos)
    job = _job_row(repo, job_id)
    assert job["status"] == "cancelled"

    # A succeeded job is equally protected.
    legacy_repo = TaskRepository(connect_task_db(tmp_path / "legacy2.sqlite"))
    from app.task_engine.models import CreateJob

    (tmp_path / "legacy-empty-2").mkdir(parents=True, exist_ok=True)
    legacy_job = legacy_repo.create_job(
        CreateJob(directory=str(tmp_path / "legacy-empty-2"), config_json="{}")
    )
    initialize_job(legacy_repo, legacy_job.job_id)
    assert _job_row(legacy_repo, legacy_job.job_id)["status"] == "succeeded"
    legacy_repo.record_initialization_error(
        legacy_job.job_id,
        ExecutionError(SOURCE_MISSING, "late error on legacy job"),
    )
    assert _job_row(legacy_repo, legacy_job.job_id)["status"] == "succeeded"


def test_complete_but_missing_video_rows_is_integrity_error(tmp_path):
    repo, job_id, snapshot = _make_strict_job(tmp_path)
    initialize_job(repo, job_id)
    assert _job_row(repo, job_id)["initialization_state"] == "complete"

    # Corrupt one video row's path so the expected set no longer matches.
    expected = snapshot.video_paths[0]
    actual = snapshot.video_paths[1]
    repo.conn.execute(
        "UPDATE task_videos SET path=? WHERE job_id=? AND path=?",
        ("C:/corrupted.mp4", job_id, expected),
    )
    repo.conn.commit()

    status = advance_job(repo, job_id)
    job = _job_row(repo, job_id)
    assert job["status"] == "needs_attention"
    error = json.loads(job["last_error_json"])
    assert error["code"] == STORAGE_INTEGRITY_ERROR


def test_legacy_empty_directory_still_succeeds(tmp_path):
    from app.task_engine.models import CreateJob

    repo = TaskRepository(connect_task_db(tmp_path / "legacy.sqlite"))
    empty_dir = tmp_path / "legacy-empty"
    empty_dir.mkdir(parents=True, exist_ok=True)
    job = repo.create_job(CreateJob(directory=str(empty_dir), config_json="{}"))
    videos = initialize_job(repo, job.job_id)
    assert videos == []
    row = _job_row(repo, job.job_id)
    assert row["status"] == "succeeded"
    assert row["initialization_state"] == "legacy"
    assert _counts(repo, job.job_id) == (0, 0)


def test_worker_skips_legacy_missing_directory(tmp_path):
    from app.task_engine.models import CreateJob

    repo = TaskRepository(connect_task_db(tmp_path / "legacy.sqlite"))
    job = repo.create_job(
        CreateJob(directory=str(tmp_path / "never-created"), config_json="{}")
    )
    worker = TaskWorker(repo, worker_id="w-legacy", adapters={}, lease_seconds=10)
    # Legacy pending job with a missing directory: skipped, stays pending.
    assert worker._initialize_pending_jobs() == 0
    assert _job_row(repo, job.job_id)["status"] == "pending"


def _request_digest(repo, job_id):
    row = repo.conn.execute(
        "SELECT request_digest FROM task_submission_requests WHERE job_id=?",
        (job_id,),
    ).fetchone()
    return row["request_digest"]
