"""Tests for the job orchestrator — job initialisation, video discovery, stage chaining."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.task_engine.artifacts import make_artifact_id
from app.task_engine.fingerprints import sha256_file
from app.task_engine.models import ArtifactRef, CreateJob
from app.task_engine.orchestrator import (
    advance_job,
    discover_videos,
    initialize_job,
    _STAGE_ORDER,
)
from app.task_engine.repository import TaskRepository
from app.task_engine.schema import connect_task_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    conn = connect_task_db(tmp_path / "task.db")
    yield conn
    conn.close()


@pytest.fixture
def repo(db):
    return TaskRepository(db)


@pytest.fixture
def video_dir(tmp_path):
    d = tmp_path / "videos"
    d.mkdir()
    for name in ("a.mp4", "b.mp4", "c.mp4"):
        (d / name).write_text(f"fake-{name}", encoding="utf-8")
    # Non-video file that should be ignored.
    (d / "readme.txt").write_text("not a video", encoding="utf-8")
    return d


# ---------------------------------------------------------------------------
# discover_videos
# ---------------------------------------------------------------------------

def test_discover_videos_finds_mp4_mkv(video_dir: Path):
    (video_dir / "d.mkv").write_text("fake-d", encoding="utf-8")
    videos = discover_videos(str(video_dir), ".mp4,.mkv")
    assert len(videos) == 4
    assert all(v.endswith((".mp4", ".mkv")) for v in videos)
    # Should be sorted.
    basenames = [os.path.basename(v) for v in videos]
    assert basenames == sorted(basenames)


def test_discover_videos_empty_dir(tmp_path: Path):
    assert discover_videos(str(tmp_path), ".mp4") == []


def test_discover_videos_nonexistent_dir():
    assert discover_videos("/nonexistent/path", ".mp4") == []


def test_discover_videos_filters_by_extension(video_dir: Path):
    videos = discover_videos(str(video_dir), ".mp4")
    assert len(videos) == 3
    assert all(v.endswith(".mp4") for v in videos)


def test_discover_videos_default_extensions(video_dir: Path):
    videos = discover_videos(str(video_dir), "")
    # Default set: .mp4, .mkv, .avi, .mov, .webm, .ts
    assert len(videos) == 3  # a.mp4, b.mp4, c.mp4; readme.txt excluded


def test_discover_videos_recurses_into_subfolders(tmp_path: Path):
    nested = tmp_path / "creator" / "show"
    nested.mkdir(parents=True)
    (tmp_path / "top.mp4").write_text("fake-top", encoding="utf-8")
    (nested / "clip.mp4").write_text("fake-nested", encoding="utf-8")
    (nested / "notes.txt").write_text("not a video", encoding="utf-8")
    videos = discover_videos(str(tmp_path), ".mp4")
    names = sorted(Path(path).name for path in videos)
    assert names == ["clip.mp4", "top.mp4"]


# ---------------------------------------------------------------------------
# initialize_job
# ---------------------------------------------------------------------------

def test_initialize_job_creates_videos_and_stages(repo: TaskRepository, video_dir: Path):
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}", extensions=".mp4,.mkv,.ts"))
    assert job.status == "pending"

    videos = initialize_job(repo, job.job_id)
    assert len(videos) == 3  # a.mp4, b.mp4, c.mp4 (no .ts files)

    # Job should now be running.
    job_row = repo.conn.execute("SELECT status FROM task_jobs WHERE job_id=?", (job.job_id,)).fetchone()
    assert job_row["status"] == "running"

    # Videos should exist.
    vid_rows = repo.conn.execute(
        "SELECT video_id, status FROM task_videos WHERE job_id=? ORDER BY path",
        (job.job_id,),
    ).fetchall()
    assert len(vid_rows) == 3
    assert all(r["status"] == "pending" for r in vid_rows)

    # Each video should have a "discover" stage.
    for vr in vid_rows:
        stage = repo.conn.execute(
            "SELECT stage_name, status FROM task_stages WHERE video_id=?",
            (vr["video_id"],),
        ).fetchone()
        assert stage is not None
        assert stage["stage_name"] == "discover"
        assert stage["status"] == "pending"


def test_initialize_job_empty_directory(repo: TaskRepository, tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    job = repo.create_job(CreateJob(directory=str(empty), config_json="{}"))
    videos = initialize_job(repo, job.job_id)
    assert videos == []

    # Job should be succeeded immediately.
    job_row = repo.conn.execute("SELECT status FROM task_jobs WHERE job_id=?", (job.job_id,)).fetchone()
    assert job_row["status"] == "succeeded"


def test_initialize_job_skips_non_pending(repo: TaskRepository, video_dir: Path):
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)

    # Second call should be a no-op (status is now running).
    videos = initialize_job(repo, job.job_id)
    assert len(videos) == 3  # still returns the video list
    vid_rows = repo.conn.execute(
        "SELECT COUNT(*) FROM task_videos WHERE job_id=?",
        (job.job_id,),
    ).fetchone()[0]
    assert vid_rows == 3


def test_initialize_job_respects_limit(repo: TaskRepository, video_dir: Path):
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}", limit=2))
    videos = initialize_job(repo, job.job_id)
    assert len(videos) == 2
    vid_rows = repo.conn.execute(
        "SELECT COUNT(*) FROM task_videos WHERE job_id=?", (job.job_id,)
    ).fetchone()[0]
    assert vid_rows == 2


# ---------------------------------------------------------------------------
# advance_job
# ---------------------------------------------------------------------------

def test_advance_job_creates_next_stage_after_completion(repo: TaskRepository, video_dir: Path):
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)

    # Manually complete the "discover" stage for one video.
    vid = repo.conn.execute(
        "SELECT video_id FROM task_videos WHERE job_id=? LIMIT 1",
        (job.job_id,),
    ).fetchone()
    assert vid is not None
    stage = repo.conn.execute(
        "SELECT stage_id FROM task_stages WHERE video_id=? AND stage_name='discover'",
        (vid["video_id"],),
    ).fetchone()
    assert stage is not None

    # Claim and complete the stage.
    claimed = repo.claim_stage("test-worker", _utcnow())
    assert claimed is not None
    repo.complete_stage(claimed.stage_id, "test-worker", "discovered-ok")

    # Advance job — should create "sample" stage.
    status = advance_job(repo, job.job_id)
    assert status == "running"

    next_stage = repo.conn.execute(
        "SELECT stage_name FROM task_stages WHERE video_id=? AND stage_name='sample'",
        (vid["video_id"],),
    ).fetchone()
    assert next_stage is not None


def test_cancel_marks_job_cancelled(repo: TaskRepository, video_dir: Path):
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)
    repo.append_command(job.job_id, "cancel", {})

    status = advance_job(repo, job.job_id)
    assert status == "cancelled"

    job_row = repo.conn.execute(
        "SELECT status FROM task_jobs WHERE job_id=?", (job.job_id,)
    ).fetchone()
    assert job_row["status"] == "cancelled"


@pytest.mark.parametrize("order", [("retry", "cancel"), ("cancel", "retry")])
def test_cancel_supersedes_queued_retry_across_restart(tmp_path, monkeypatch, order):
    from app.task_engine import orchestrator
    from app.task_engine.worker import TaskWorker

    syncs = []
    monkeypatch.setattr(orchestrator, "request_background_sync", lambda: syncs.append(1))
    path = tmp_path / "commands.db"
    with closing(connect_task_db(path)) as conn, closing(connect_task_db(path)) as other:
        repo = TaskRepository(conn)
        job_id = repo.create_job(CreateJob(directory=str(tmp_path), config_json="{}")).job_id
        video = repo.add_video(job_id, str(tmp_path / "video.mp4"), "fp")
        repo.ensure_stage(video.video_id, "gif_clip", "clip", "A")
        repo.complete_stage(repo.claim_stage("encode", _utcnow()).stage_id, "encode", "ok")
        repo.ensure_stage(video.video_id, "materialize", "from:gif_clip")
        conn.execute("UPDATE task_jobs SET status='running'")
        conn.commit()
        TaskRepository(other).append_command(job_id, order[0], {})
        repo.append_command(job_id, order[1], {})
        # The first worker observes the command but exits after cancelling
        # the claimed stage. Only the next process will handle the job.
        assert TaskWorker(repo, "first", {}).run_once()

    with closing(connect_task_db(path)) as conn:
        repo = TaskRepository(conn)
        worker = TaskWorker(repo, "restarted", {})
        assert worker.run_once()
        assert not worker.run_once()
        # An explicit retry after cancellation still has no failed work.
        repo.append_command(job_id, "retry", {})
        assert worker.run_once() and not worker.run_once()
        assert conn.execute("SELECT status FROM task_jobs").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT status FROM task_videos").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT status FROM task_stages WHERE stage_name='materialize'").fetchone()[0] == "cancelled"
        assert not conn.execute("SELECT 1 FROM task_commands WHERE status='pending'").fetchone()
        assert not conn.execute("SELECT 1 FROM task_result_snapshots").fetchone()
        assert not conn.execute("SELECT 1 FROM task_events WHERE kind='job.succeeded'").fetchone()
        assert not syncs


def test_late_materialize_cannot_be_created_or_claimed_after_cancel(repo, tmp_path):
    job_id = repo.create_job(CreateJob(directory=str(tmp_path), config_json="{}")).job_id
    video = repo.add_video(job_id, str(tmp_path / "video.mp4"), "fp")
    stage = repo.ensure_stage(video.video_id, "gif_clip", "clip", "A")
    repo.claim_stage("encode", _utcnow())
    repo.complete_stage(stage.stage_id, "encode", "done")
    repo.conn.execute("UPDATE task_jobs SET status='running'")
    repo.conn.commit()
    with closing(connect_task_db(tmp_path / "task.db")) as other:
        peer = TaskRepository(other)
        observed = []

        def interleave(statement):
            if not observed and "SELECT stage_id FROM task_stages WHERE video_id=" in statement:
                peer.append_command(job_id, "cancel", {})
                observed.append(advance_job(peer, job_id))

        repo.conn.set_trace_callback(interleave)
        try:
            assert advance_job(repo, job_id) == "cancelled"
        finally:
            repo.conn.set_trace_callback(None)
        assert observed == ["cancelled"]
    assert not repo.conn.execute("SELECT 1 FROM task_stages WHERE stage_name='materialize'").fetchone()
    # A previous worker could already have left this pending row behind.
    repo.ensure_stage(video.video_id, "materialize", "from:gif_clip")
    assert repo.claim_stage("late", _utcnow()) is None


def test_retry_after_cancel_can_repair_failure_but_keeps_cancelled_video(repo, video_dir):
    from app.task_engine.models import StageError

    job_id = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}")).job_id
    initialize_job(repo, job_id)
    first = repo.claim_stage("worker", _utcnow())
    repo.fail_stage(first.stage_id, "worker", StageError("test", "failure", transient=False))
    assert advance_job(repo, job_id) == "running"
    stale = repo.append_command(job_id, "retry", {})
    repo.append_command(job_id, "cancel", {})
    assert advance_job(repo, job_id) == "cancelled"
    # A worker holding a stale command ID cannot reapply the superseded retry.
    from app.task_engine.orchestrator import _retry_job
    _retry_job(repo, job_id, stale)
    assert repo.claim_stage("late", _utcnow()) is None
    repo.append_command(job_id, "retry", {})
    assert advance_job(repo, job_id) == "running"
    for _ in _STAGE_ORDER:
        stage = repo.claim_stage("test-worker", _utcnow())
        if stage is None:
            break
        assert stage.video_id == first.video_id
        _finish_stage(repo, stage, job_id, video_dir)
        advance_job(repo, job_id)
    assert sorted(r[0] for r in repo.conn.execute("SELECT status FROM task_videos")) == [
        "cancelled", "cancelled", "succeeded",
    ]
    assert advance_job(repo, job_id) == "cancelled"


def test_cancel_before_empty_directory_initialization_never_schedules_sync(repo, tmp_path, monkeypatch):
    from app.task_engine import orchestrator
    from app.task_engine.worker import TaskWorker

    syncs = []
    monkeypatch.setattr(orchestrator, "request_background_sync", lambda: syncs.append(1))
    job_id = repo.create_job(CreateJob(directory=str(tmp_path), config_json="{}")).job_id
    repo.append_command(job_id, "retry", {})
    repo.append_command(job_id, "cancel", {})
    worker = TaskWorker(repo, "empty", {})
    assert worker.run_once() and not worker.run_once()
    assert advance_job(repo, job_id) == "cancelled"
    assert not syncs


def test_retry_resets_failed_stages(repo: TaskRepository, video_dir: Path):
    from app.task_engine.models import StageError
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)

    # Fail the first video's stage.
    stage = repo.claim_stage("test-worker", _utcnow())
    assert stage is not None
    repo.fail_stage(stage.stage_id, "test-worker", StageError("test_fail", "test error", transient=False))

    # Advance — should see job as needs_attention.
    status = advance_job(repo, job.job_id)
    assert status == "running"  # other videos still pending

    # Issue retry.
    repo.append_command(job.job_id, "retry", {})
    status = advance_job(repo, job.job_id)

    # Failed stage should be reset to pending.
    reset = repo.conn.execute(
        "SELECT status, attempt_count FROM task_stages WHERE stage_id=?",
        (stage.stage_id,),
    ).fetchone()
    assert reset["status"] == "pending"
    assert reset["attempt_count"] == 0


def test_job_runs_after_first_completion(repo: TaskRepository, video_dir: Path):
    """After completing the first stage, job is running (more stages to process)."""
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)

    # Complete one discover stage — job should still be running.
    s = repo.claim_stage("test-worker", _utcnow())
    assert s is not None
    repo.complete_stage(s.stage_id, "test-worker", "done")
    status = advance_job(repo, job.job_id)
    assert status == "running"  # more stages to process

    # Verify the next stage was created.
    next_stage = repo.conn.execute(
        "SELECT stage_name FROM task_stages WHERE stage_name='sample' LIMIT 1"
    ).fetchone()
    assert next_stage is not None


def _finish_stage(repo, stage, job_id, root):
    """Simulate a successful pipeline, including evidence of a zero-clip ranking."""
    if stage.stage_name != "rank_dedup":
        repo.complete_stage(stage.stage_id, "test-worker", f"done-{stage.stage_name}")
        return
    path = root / f"{stage.video_id}.json"
    path.write_text('{"stage":"rank_dedup","schema_version":1,"clip_count":0,"clips":[]}')
    kind = "rank_dedup_manifest"
    ref = ArtifactRef(
        make_artifact_id(stage_id=stage.stage_id, artifact_kind=kind, clip_id=None,
                         normalized_path=str(path)),
        job_id, stage.video_id, stage.stage_name, None, str(path), sha256_file(path),
        path.stat().st_size, "{}", stage.stage_id, kind,
    )
    repo.complete_stage_with_artifacts(stage.stage_id, "test-worker", "done-rank_dedup", (ref,))


def test_job_reaches_terminal_when_last_stage_completes(repo: TaskRepository, video_dir: Path):
    """Regression: when a video's final stage completes, the job must reach a
    terminal state instead of staying ``running`` forever.

    Previously ``all_terminal`` was computed *before* ``_advance_video_stages``
    ran, so the video's transition to ``succeeded`` (which happens inside
    ``_aggregate_video_status``) was never observed and the job stayed running.
    """
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)

    # Drive every video through the full stage chain.
    for _ in range(3 * len(_STAGE_ORDER)):
        s = repo.claim_stage("test-worker", _utcnow())
        if s is None:
            break
        _finish_stage(repo, s, job.job_id, video_dir)
        advance_job(repo, job.job_id)

    job_row = repo.conn.execute(
        "SELECT status FROM task_jobs WHERE job_id=?", (job.job_id,)
    ).fetchone()
    assert job_row["status"] == "succeeded"
    assert repo.conn.execute(
        "SELECT COUNT(*) FROM task_stages WHERE stage_name='materialize' AND status='succeeded'"
    ).fetchone()[0] == 3

    # Every video should be succeeded too.
    pending = repo.conn.execute(
        "SELECT COUNT(*) FROM task_videos WHERE job_id=? AND status != 'succeeded'",
        (job.job_id,),
    ).fetchone()[0]
    assert pending == 0


def test_job_terminal_with_one_failed_video(repo: TaskRepository, video_dir: Path):
    """A job with one failed video and the rest succeeded must reach
    ``needs_attention`` (terminal), not stay ``running``."""
    from app.task_engine.models import StageError

    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}"))
    initialize_job(repo, job.job_id)

    # Fail the first video's discover stage permanently.
    first = repo.claim_stage("test-worker", _utcnow())
    assert first is not None
    repo.fail_stage(first.stage_id, "test-worker", StageError("bad", "broken", transient=False))
    advance_job(repo, job.job_id)

    # Complete the other two videos fully.
    for _ in range(2 * len(_STAGE_ORDER)):
        s = repo.claim_stage("test-worker", _utcnow())
        if s is None:
            break
        _finish_stage(repo, s, job.job_id, video_dir)
        advance_job(repo, job.job_id)

    job_row = repo.conn.execute(
        "SELECT status FROM task_jobs WHERE job_id=?", (job.job_id,)
    ).fetchone()
    assert job_row["status"] == "needs_attention"


# ---------------------------------------------------------------------------
# Integration with worker
# ---------------------------------------------------------------------------

def test_worker_initializes_pending_jobs(repo: TaskRepository, video_dir: Path):
    """Worker.run_once should initialize pending jobs automatically."""
    job = repo.create_job(CreateJob(directory=str(video_dir), config_json="{}", extensions=".mp4,.mkv,.ts"))
    assert job.status == "pending"

    from app.task_engine.worker import TaskWorker
    worker = TaskWorker(repo, "test-worker", {})

    # run_once should pick up the pending job.
    result = worker.run_once()
    assert result is True

    # Job should now be running with videos.
    vids = repo.conn.execute(
        "SELECT COUNT(*) FROM task_videos WHERE job_id=?", (job.job_id,)
    ).fetchone()[0]
    assert vids == 3


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)
