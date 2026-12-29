"""Interrupted ranking must never silently publish a subset of its clips."""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone

import pytest

from app.task_engine import orchestrator
from app.task_engine.artifacts import make_artifact_id, resolve_materialize_inputs
from app.task_engine.execution_models import PreparedJob
from app.task_engine.fingerprints import sha256_file
from app.task_engine.models import ArtifactRef, CreateJob
from app.task_engine.orchestrator import advance_job
from app.task_engine.repository import TaskRepository
from app.task_engine.schema import connect_task_db
from app.task_engine.worker import TaskWorker


@pytest.fixture
def job(tmp_path):
    with closing(connect_task_db(tmp_path / "tasks.db")) as conn:
        repo = TaskRepository(conn)
        command = CreateJob(str(tmp_path), json.dumps({"task_work_dir": str(tmp_path / "work")}))
        job_id = repo.submit_prepared_job(PreparedJob(command, "config")).job_id
        video_id = repo.add_video(job_id, str(tmp_path / "video.mp4"), "fp").video_id
        conn.execute("UPDATE task_jobs SET status='running'")
        conn.execute("UPDATE task_videos SET status='running'")
        conn.commit()
        yield repo, job_id, video_id


def _rank(job, tmp_path, ids=("a", "b", "c")):
    repo, job_id, video_id = job
    stage = repo.ensure_stage(video_id, "rank_dedup", "from:synthesize")
    repo.claim_stage("rank", datetime.now(timezone.utc))
    path = tmp_path / "rank.json"
    path.write_text(json.dumps({
        "schema_version": 1, "stage": "rank_dedup", "clip_count": len(ids),
        "clips": [{"clip_id": cid} for cid in ids],
    }), encoding="utf-8")
    kind = "rank_dedup_manifest"
    ref = ArtifactRef(
        make_artifact_id(stage_id=stage.stage_id, artifact_kind=kind, clip_id=None,
                         normalized_path=str(path)),
        job_id, video_id, "rank_dedup", None, str(path), sha256_file(path),
        path.stat().st_size, "{}", stage.stage_id, kind,
    )
    repo.complete_stage_with_artifacts(stage.stage_id, "rank", "rank", (ref,))
    return path


def _clip(job, cid, status="succeeded", key=None):
    repo, _, video_id = job
    stage = repo.ensure_stage(video_id, "gif_clip", key or f"from:rank_dedup:clip:{cid}", cid)
    repo.conn.execute("UPDATE task_stages SET status=? WHERE stage_id=?", (status, stage.stage_id))
    repo.conn.commit()
    return stage.stage_id


def _clips(repo):
    return [tuple(row) for row in repo.conn.execute(
        "SELECT clip_id,status,stage_id FROM task_stages WHERE stage_name='gif_clip' ORDER BY clip_id"
    )]


def _materialize_count(repo):
    return repo.conn.execute("SELECT COUNT(*) FROM task_stages WHERE stage_name='materialize'").fetchone()[0]


def test_fanout_is_atomic_and_real_worker_resumes_after_rollback(job, tmp_path):
    repo, job_id, _ = job
    _rank(job, tmp_path)
    repo.conn.execute(
        """CREATE TEMP TRIGGER interrupt BEFORE INSERT ON task_stages WHEN NEW.clip_id='b'
           BEGIN SELECT RAISE(ABORT, 'interrupted'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        advance_job(repo, job_id)
    assert not repo.conn.in_transaction
    assert not _clips(repo)
    assert not _materialize_count(repo)
    with closing(connect_task_db(tmp_path / "tasks.db")) as conn:
        restarted = TaskRepository(conn)
        assert TaskWorker(restarted, "new", {}).run_once()
        assert [cid for cid, _, _ in _clips(restarted)] == ["a", "b", "c"]


@pytest.mark.parametrize("status", ["pending", "succeeded"])
def test_partial_fanout_fills_only_missing_clips(job, tmp_path, status):
    repo, job_id, _ = job
    _rank(job, tmp_path)
    first = _clip(job, "a", status)
    assert advance_job(repo, job_id) == "running"
    rows = _clips(repo)
    assert rows[0] == ("a", status, first)
    assert [r[:2] for r in rows[1:]] == [("b", "pending"), ("c", "pending")]
    assert not _materialize_count(repo)
    assert advance_job(repo, job_id) == "running"
    assert _clips(repo) == rows


def test_worker_resumes_after_last_existing_clip_commit(job, tmp_path):
    repo, _, _ = job
    _rank(job, tmp_path)
    _clip(job, "a")
    assert TaskWorker(repo, "new", {}).run_once()
    assert [(cid, status) for cid, status, _ in _clips(repo)] == [
        ("a", "succeeded"), ("b", "pending"), ("c", "pending"),
    ]
    assert not _materialize_count(repo)


def test_linear_commit_during_aggregation_cannot_finish_video_early(job, tmp_path, monkeypatch):
    repo, job_id, vid = job
    stage = repo.ensure_stage(vid, "discover", "input:video.mp4")
    aggregate = orchestrator._aggregate_video_status
    with closing(connect_task_db(tmp_path / "tasks.db")) as conn, monkeypatch.context() as patch:
        other = TaskRepository(conn)
        assert other.claim_stage("other", datetime.now(timezone.utc)).stage_id == stage.stage_id

        def finish_during_advance(*args):
            other.complete_stage(stage.stage_id, "other", "discover")
            aggregate(*args)

        patch.setattr(orchestrator, "_aggregate_video_status", finish_during_advance)
        assert advance_job(repo, job_id) == "running"
    assert TaskWorker(repo, "restart", {}).run_once()
    assert repo.conn.execute("SELECT status FROM task_stages WHERE stage_name='sample'").fetchone()[0] == "pending"


@pytest.mark.parametrize("ranked", [True, False], ids=["ranked", "legacy-clips"])
def test_final_clip_commit_after_readiness_check_still_requires_publication(job, tmp_path, monkeypatch, ranked):
    repo, job_id, vid = job
    if ranked:
        _rank(job, tmp_path, ("a", "b"))
    _clip(job, "a")
    _clip(job, "b", "pending")
    check_ready = orchestrator._check_create_materialize

    with closing(connect_task_db(tmp_path / "tasks.db")) as other_conn, monkeypatch.context() as patch:
        other = TaskRepository(other_conn)
        last = other.claim_stage("other", datetime.now(timezone.utc))
        assert last is not None and last.clip_id == "b"

        def finish_between_check_and_aggregation(*args):
            check_ready(*args)
            assert not _materialize_count(repo)
            # The other process exits just after this commit, before advance_job.
            other.complete_stage(last.stage_id, "other", "gif_clip")

        patch.setattr(orchestrator, "_check_create_materialize", finish_between_check_and_aggregation)
        assert advance_job(repo, job_id) == "running"

    assert [status for _, status, _ in _clips(repo)] == ["succeeded", "succeeded"]
    assert repo.conn.execute("SELECT status FROM task_videos WHERE video_id=?", (vid,)).fetchone()[0] == "running"
    worker = TaskWorker(repo, "idle", {}, stage_names=("vlm",))
    assert worker.run_once()
    assert _materialize_count(repo) == 1
    assert not worker.run_once()  # another stage class owns pending publication
    mat = repo.claim_stage("publisher", datetime.now(timezone.utc))
    assert mat is not None and mat.stage_name == "materialize"
    repo.complete_stage(mat.stage_id, "publisher", "materialize")
    assert worker.run_once()
    assert repo.conn.execute("SELECT status FROM task_jobs").fetchone()[0] == "succeeded"
    assert not worker.run_once()


@pytest.mark.parametrize("raw", [b"null", b"false", b"0", b"[]", b'"not an object"'])
def test_non_object_rank_with_matching_hash_needs_attention_once(job, tmp_path, raw):
    repo, _, vid = job
    path = _rank(job, tmp_path, ())
    path.write_bytes(raw)
    repo.conn.execute("UPDATE task_artifacts SET sha256=?, size_bytes=?", (sha256_file(path), len(raw)))
    repo.conn.commit()
    worker = TaskWorker(repo, "recovery", {})
    assert worker.run_once()
    assert repo.conn.execute("SELECT status FROM task_jobs").fetchone()[0] == "needs_attention"
    assert repo.conn.execute("SELECT status FROM task_videos").fetchone()[0] == "needs_attention"
    assert not _clips(repo) and not _materialize_count(repo)
    assert not worker.run_once()
    assert repo.conn.execute(
        "SELECT COUNT(*) FROM task_events WHERE kind='rank_dedup.manifest_error'"
    ).fetchone()[0] == 1
    with pytest.raises(ValueError, match="JSON object"):
        resolve_materialize_inputs(repo.conn, vid)


def test_worker_resumes_after_linear_commit_but_ignores_non_running_jobs(job):
    repo, _, vid = job
    stage = repo.ensure_stage(vid, "discover", "input:video.mp4")
    repo.claim_stage("old", datetime.now(timezone.utc))
    repo.complete_stage(stage.stage_id, "old", "discover")
    worker = TaskWorker(repo, "new", {})
    for status in ("needs_attention", "cancelled"):
        repo.conn.execute("UPDATE task_jobs SET status=?", (status,))
        repo.conn.commit()
        assert not worker.run_once()
    repo.conn.execute("UPDATE task_jobs SET status='running'")
    repo.conn.commit()
    assert worker.run_once()
    assert repo.conn.execute("SELECT status FROM task_stages WHERE stage_name='sample'").fetchone()[0] == "pending"


@pytest.mark.parametrize("extra", ["alien", "a"])
def test_unknown_or_duplicate_clips_cannot_publish(job, tmp_path, extra):
    repo, job_id, vid = job
    _rank(job, tmp_path, ("a", "b"))
    _clip(job, "a", "needs_attention")
    _clip(job, extra, "needs_attention", "another-key")
    assert advance_job(repo, job_id) == "needs_attention"
    assert not _materialize_count(repo)
    with pytest.raises(ValueError, match="gif_clip"):
        resolve_materialize_inputs(repo.conn, vid)


def test_resolver_refuses_truncated_nonempty_fanout(job, tmp_path):
    repo, _, vid = job
    _rank(job, tmp_path)
    _clip(job, "a", "needs_attention")
    with pytest.raises(ValueError, match="gif_clip"):
        resolve_materialize_inputs(repo.conn, vid)


def test_complete_fanout_is_idempotent_and_rechecked_before_publish(job, tmp_path, monkeypatch):
    from app.task_engine.artifacts import resolve

    repo, job_id, vid = job
    path = _rank(job, tmp_path)
    for cid in "abc":
        _clip(job, cid, "pending")
    rows = _clips(repo)
    checks = []
    validate = resolve.validate_rank_manifest_with_db_lineage

    def counted(*args, **kwargs):
        checks.append(True)
        return validate(*args, **kwargs)

    monkeypatch.setattr(resolve, "validate_rank_manifest_with_db_lineage", counted)
    for _ in range(4):
        advance_job(repo, job_id)
    assert _clips(repo) == rows
    assert len(checks) == 1
    repo.conn.execute("UPDATE task_stages SET status='needs_attention' WHERE stage_name='gif_clip'")
    repo.conn.commit()
    assert len(resolve_materialize_inputs(repo.conn, vid).stage_statuses) == 3
    assert len(checks) == 2
    path.write_bytes(path.read_bytes().replace(b'"a"', b'"z"'))
    with pytest.raises(ValueError, match="SHA-256"):
        resolve_materialize_inputs(repo.conn, vid)


def test_cancel_command_suppresses_repair(job, tmp_path):
    repo, job_id, _ = job
    _rank(job, tmp_path)
    repo.append_command(job_id, "cancel", {})
    assert TaskWorker(repo, "new", {}).run_once()
    assert repo.conn.execute("SELECT status FROM task_jobs").fetchone()[0] == "cancelled"
    assert not _clips(repo)
    assert not _materialize_count(repo)


def test_rank_without_its_registered_manifest_cannot_be_aggregated_as_success(job):
    repo, job_id, vid = job
    stage = repo.ensure_stage(vid, "rank_dedup", "from:synthesize")
    repo.claim_stage("old", datetime.now(timezone.utc))
    repo.complete_stage(stage.stage_id, "old", "rank")
    assert advance_job(repo, job_id) == "needs_attention"
    assert repo.conn.execute("SELECT status FROM task_videos").fetchone()[0] == "needs_attention"
    assert not _materialize_count(repo)


@pytest.mark.parametrize("status", ["pending", "leased", "running", "retry_wait"])
def test_idle_stage_class_does_not_disturb_other_workers(job, tmp_path, status):
    repo, _, _ = job
    _rank(job, tmp_path)
    first = _clip(job, "a", status)
    worker = TaskWorker(repo, "gpu", {}, stage_names=("vlm",))
    assert not worker.run_once()
    assert _clips(repo) == [("a", status, first)]
    assert not _materialize_count(repo)


def test_concurrent_recovery_keeps_manifest_order_and_emits_one_event(job, tmp_path):
    repo, job_id, _ = job
    _rank(job, tmp_path, ("c", "a", "b"))
    ready = threading.Barrier(2)

    def resume():
        with closing(connect_task_db(tmp_path / "tasks.db")) as conn:
            ready.wait(timeout=10)
            return advance_job(TaskRepository(conn), job_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(resume) for _ in range(2)]
        assert [task.result(timeout=20) for task in attempts] == ["running", "running"]
    clips = [repo.claim_stage("worker", datetime.now(timezone.utc)).clip_id for _ in range(3)]
    assert clips == ["c", "a", "b"]
    assert len(_clips(repo)) == 3
    assert repo.conn.execute(
        "SELECT COUNT(*) FROM task_events WHERE kind='rank_dedup.completed'"
    ).fetchone()[0] == 1
