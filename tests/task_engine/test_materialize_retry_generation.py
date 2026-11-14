"""Materialize retry invalidation, generation binding and claim-gate tests.

Runs the real TaskWorker against a fake materialize adapter that returns a
validated v1 result pair, so snapshot commits, retry invalidation and the
claim gate are exercised end to end.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.task_engine.artifacts import make_artifact_id
from app.task_engine.orchestrator import advance_job
from app.task_engine.repository import StaleResultError, TaskRepository
from app.task_engine.schema import connect_task_db
from app.task_engine.stages import StageContext, StageResult
from app.task_engine.worker import TaskWorker

T0 = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)


class FakeMaterializeAdapter:
    name = "materialize"
    version = "1"

    def __init__(self, artifacts: tuple):
        self._artifacts = artifacts
        self.calls = 0

    def run(self, context: StageContext) -> StageResult:
        self.calls += 1
        return StageResult(
            output_key="materialize", artifacts=self._artifacts, metrics={}
        )


class Harness:
    """Job + video + terminal gif_clips + a pending materialize stage."""

    def __init__(self, tmp_path: Path, *, clips=("clip-A", "clip-B")):
        self.tmp_path = tmp_path
        self.conn = connect_task_db(tmp_path / "db.sqlite")
        self.repo = TaskRepository(self.conn)
        self.worker = TaskWorker(
            self.repo, worker_id="w1", adapters={}, lease_seconds=60
        )
        now = datetime.now(timezone.utc).isoformat()
        self.export_base = tmp_path / "export"
        self.formal_dir = self.export_base / "adaptive_test" / "video"
        self.work_base = tmp_path / "work"
        self.conn.execute(
            "INSERT INTO task_jobs (job_id, directory, directory_key, config_json, "
            "status, created_at, updated_at) VALUES ('job-1', ?, ?, ?, 'running', ?, ?)",
            (
                str(tmp_path),
                str(tmp_path),
                json.dumps(
                    {
                        "task_work_dir": str(self.work_base),
                        "export_base_dir": str(self.export_base),
                    }
                ),
                now,
                now,
            ),
        )
        self.conn.execute(
            "INSERT INTO task_videos (video_id, job_id, path, fingerprint, status, "
            "created_at, updated_at) VALUES ('video-1', 'job-1', ?, 'fp', 'running', ?, ?)",
            (str(tmp_path / "video.mp4"), now, now),
        )
        self.clips = list(clips)
        clip_src = tmp_path / "clip-work"
        clip_src.mkdir(parents=True, exist_ok=True)
        for clip_id in self.clips:
            self.conn.execute(
                "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
                "input_key, status, attempt_count, created_at, updated_at) "
                "VALUES (?, 'video-1', 'gif_clip', ?, ?, 'succeeded', 1, ?, ?)",
                (f"gc-{clip_id}", clip_id, f"from:rank_dedup:clip:{clip_id}", now, now),
            )
            # Succeeded clips need their gif_file + manifest artifacts for
            # the materialize input resolver.
            clip_gif = clip_src / f"{clip_id}.gif"
            clip_gif.write_bytes(b"GIF89a-clip-" + clip_id.encode())
            clip_manifest = clip_src / f"{clip_id}_manifest.json"
            clip_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "stage": "gif_clip",
                        "clip_id": clip_id,
                        "gif_path": str(clip_gif),
                        "gif_name": f"{clip_id}.gif",
                        "sha256": hashlib.sha256(clip_gif.read_bytes()).hexdigest(),
                        "start_ts": 1.0,
                        "end_ts": 4.0,
                        "size_bytes": clip_gif.stat().st_size,
                        "status": "succeeded",
                    }
                )
            )
            self.conn.execute(
                "INSERT INTO task_artifacts (artifact_id, job_id, video_id, "
                "stage_name, clip_id, path, sha256, size_bytes, provenance_json, "
                "created_at, stage_id, artifact_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    make_artifact_id(
                        stage_id=f"gc-{clip_id}", artifact_kind="gif_file",
                        clip_id=clip_id, normalized_path=str(clip_gif.as_posix()),
                    ),
                    "job-1", "video-1", "gif_clip", clip_id, str(clip_gif),
                    hashlib.sha256(clip_gif.read_bytes()).hexdigest(),
                    clip_gif.stat().st_size, "{}", now, f"gc-{clip_id}", "gif_file",
                ),
            )
            self.conn.execute(
                "INSERT INTO task_artifacts (artifact_id, job_id, video_id, "
                "stage_name, clip_id, path, sha256, size_bytes, provenance_json, "
                "created_at, stage_id, artifact_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    make_artifact_id(
                        stage_id=f"gc-{clip_id}", artifact_kind="gif_clip_manifest",
                        clip_id=clip_id, normalized_path=str(clip_manifest.as_posix()),
                    ),
                    "job-1", "video-1", "gif_clip", clip_id, str(clip_manifest),
                    hashlib.sha256(clip_manifest.read_bytes()).hexdigest(),
                    clip_manifest.stat().st_size, "{}", now, f"gc-{clip_id}",
                    "gif_clip_manifest",
                ),
            )
        self.conn.execute(
            "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
            "input_key, status, attempt_count, created_at, updated_at) "
            "VALUES ('stage-m1', 'video-1', 'materialize', NULL, 'from:gif_clip', "
            "'pending', 0, ?, ?)",
            (now, now),
        )
        self.conn.commit()

    # -- builders ---------------------------------------------------------

    def set_clip_status(self, clip_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE task_stages SET status=? WHERE stage_id=?",
            (status, f"gc-{clip_id}"),
        )
        self.conn.commit()

    def build_result_pair(self, *, tag: str = "one"):
        self.formal_dir.mkdir(parents=True, exist_ok=True)
        gif = self.formal_dir / f"clip-A-{tag}.gif"
        gif.write_bytes(b"GIF89a-" + tag.encode())
        result_doc = {
            "schema_version": 1,
            "stage": "materialize",
            "video_name": "video",
            "video_path": str(self.tmp_path / "video.mp4"),
            "formal_export_dir": str(self.formal_dir),
            "gif_count": 1,
            "succeeded": [
                {
                    "clip_id": "clip-A",
                    "formal_path": str(gif),
                    "sha256": hashlib.sha256(gif.read_bytes()).hexdigest(),
                    "start_ts": 1.0,
                    "end_ts": 4.0,
                    "gif_name": gif.name,
                    "size_bytes": gif.stat().st_size,
                }
            ],
            "failed": [],
            "cancelled": [],
            "gif_clip_terminal_statuses": [],
        }
        manifest_doc = {
            "schema_version": 1,
            "stage": "materialize",
            "gif_count": 1,
            "failed_count": 0,
            "cancelled_count": 0,
            "formal_export_dir": str(self.formal_dir),
            "output_key": "materialize",
        }
        # Artifacts live inside the generation work dir of the stage.
        work_dir = self.work_base / "materialize" / "stage-m1"
        work_dir.mkdir(parents=True, exist_ok=True)
        result_path = work_dir / "video_result.json"
        manifest_path = work_dir / "materialize_manifest.json"
        result_bytes = json.dumps(result_doc).encode("utf-8")
        manifest_bytes = json.dumps(manifest_doc).encode("utf-8")
        result_path.write_bytes(result_bytes)
        manifest_path.write_bytes(manifest_bytes)
        artifacts = (
            self._ref(result_path, "result", result_bytes),
            self._ref(manifest_path, "materialize_manifest", manifest_bytes),
        )
        return FakeMaterializeAdapter(artifacts)

    def _ref(self, path: Path, kind: str, content: bytes):
        from app.task_engine.models import ArtifactRef

        return ArtifactRef(
            artifact_id=make_artifact_id(
                stage_id="stage-m1",
                artifact_kind=kind,
                clip_id=None,
                normalized_path=str(path.as_posix()),
            ),
            job_id="job-1",
            video_id="video-1",
            stage_name="materialize",
            clip_id=None,
            path=str(path),
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            provenance_json="{}",
            stage_id="stage-m1",
            artifact_kind=kind,
        )

    # -- assertions -------------------------------------------------------

    def materialize_row(self):
        return self.conn.execute(
            "SELECT status, result_generation, output_key, attempt_count "
            "FROM task_stages WHERE stage_id='stage-m1'"
        ).fetchone()

    def snapshot_rows(self):
        return self.conn.execute(
            "SELECT generation, outcome FROM task_result_snapshots "
            "WHERE stage_id='stage-m1' ORDER BY generation"
        ).fetchall()

    def artifact_count(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM task_artifacts WHERE stage_id='stage-m1'"
        ).fetchone()[0]


def test_worker_materialize_commit_persists_generation_snapshot(tmp_path):
    harness = Harness(tmp_path)
    adapter = harness.build_result_pair()
    harness.worker._adapters["materialize"] = adapter

    assert harness.worker.run_once(now=T0) is True
    row = harness.materialize_row()
    assert row["status"] == "succeeded"
    assert row["result_generation"] == 0
    snapshots = harness.snapshot_rows()
    assert len(snapshots) == 1 and snapshots[0]["generation"] == 0
    assert harness.artifact_count() == 2

    # The work dir for g0 keeps the legacy unsuffixed layout.
    assert (harness.work_base / "materialize" / "stage-m1" / ".stage_result.json").exists()


def test_stale_generation_normal_path_ends_execution_quietly(tmp_path):
    harness = Harness(tmp_path)
    adapter = harness.build_result_pair()
    harness.worker._adapters["materialize"] = adapter

    # The generation moves after the claim but before the commit.
    original_claim = harness.repo.claim_stage

    def _claim_and_bump(worker_id, now, lease_seconds=60, stage_names=None):
        record = original_claim(worker_id, now, lease_seconds, stage_names)
        if record is not None and record.stage_name == "materialize":
            harness.conn.execute(
                "UPDATE task_stages SET result_generation=1 WHERE stage_id=?",
                (record.stage_id,),
            )
            harness.conn.commit()
        return record

    harness.worker._repo.claim_stage = _claim_and_bump
    original_run = TaskWorker._run_stage

    def _run_stage(self, stage, now):
        return original_run(self, stage, now)

    result = harness.worker.run_once(now=T0)
    assert result is True

    # The stale execution ended without failing the current generation.
    row = harness.materialize_row()
    assert row["status"] == "leased"  # lease still held, nothing committed
    assert row["result_generation"] == 1
    assert len(harness.snapshot_rows()) == 0
    events = {
        r["kind"]
        for r in harness.conn.execute("SELECT kind FROM task_events").fetchall()
    }
    assert "stage.failed" not in events


def test_stale_generation_recovery_path_not_swallowed(tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    adapter = harness.build_result_pair()
    harness.worker._adapters["materialize"] = adapter

    # Claim + save the recovery envelope at generation 0, then crash
    # before commit (lease expires, generation unchanged).
    record = harness.repo.claim_stage("w1", T0, 60)
    assert record is not None and record.stage_name == "materialize"
    context = harness.worker._build_context(record)
    from app.task_engine.stages import StageResult

    harness.worker._save_result(
        context.work_dir,
        StageResult(
            output_key="materialize", artifacts=adapter._artifacts, metrics={}
        ),
        record,
    )
    harness.conn.execute(
        "UPDATE task_stages SET lease_owner=NULL, "
        "lease_expires_at='2020-01-01T00:00:00.000000+00:00' WHERE stage_id='stage-m1'"
    )
    harness.conn.commit()

    # Inject: the repository commit bumps the generation first, so the
    # recovery commit hits the generation mismatch (StaleResultError).
    original_commit = harness.repo.complete_stage_with_artifacts

    def _bump_then_commit(*args, **kwargs):
        harness.conn.execute(
            "UPDATE task_stages SET result_generation=1 WHERE stage_id='stage-m1'"
        )
        harness.conn.commit()
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(
        harness.repo, "complete_stage_with_artifacts", _bump_then_commit
    )

    worker2 = TaskWorker(
        harness.repo, worker_id="w2", adapters={"materialize": adapter},
        lease_seconds=60,
    )
    result = worker2.run_once(
        now=datetime(2026, 11, 14, 13, 0, 0, tzinfo=timezone.utc)
    )
    assert result is True

    # The stale execution ended quietly: nothing committed, no
    # media-style failure recorded for the current generation.
    row = harness.materialize_row()
    assert row["status"] == "leased"
    assert row["result_generation"] == 1
    assert len(harness.snapshot_rows()) == 0
    assert harness.artifact_count() == 0
    events = {
        r["kind"]
        for r in harness.conn.execute(
            "SELECT kind FROM task_events WHERE kind='stage.failed'"
        ).fetchall()
    }
    assert "stage.failed" not in events


def test_retry_failed_clip_invalidates_successful_materialize(tmp_path):
    harness = Harness(tmp_path)
    adapter = harness.build_result_pair()
    harness.worker._adapters["materialize"] = adapter
    assert harness.worker.run_once(now=T0) is True
    assert harness.materialize_row()["status"] == "succeeded"
    assert len(harness.snapshot_rows()) == 1

    # A gif_clip fails afterwards (retryable failure state).
    harness.set_clip_status("clip-B", "needs_attention")

    harness.repo.append_command("job-1", "retry", {})
    status = advance_job(harness.repo, "job-1")
    assert status == "running"

    row = harness.materialize_row()
    assert row["result_generation"] == 1
    assert row["status"] == "pending"
    assert row["attempt_count"] == 0
    assert row["output_key"] is None
    # Historical snapshot bytes survive; active registrations are gone.
    assert len(harness.snapshot_rows()) == 1
    assert harness.snapshot_rows()[0]["generation"] == 0
    assert harness.artifact_count() == 0
    events = {
        r["kind"]
        for r in harness.conn.execute(
            "SELECT kind FROM task_events WHERE kind='materialize.invalidated'"
        ).fetchall()
    }
    assert "materialize.invalidated" in events


def test_duplicate_retry_does_not_invalidate_succeeded_materialize(tmp_path):
    harness = Harness(tmp_path)
    adapter = harness.build_result_pair()
    harness.worker._adapters["materialize"] = adapter
    assert harness.worker.run_once(now=T0) is True

    harness.repo.append_command("job-1", "retry", {})
    advance_job(harness.repo, "job-1")

    row = harness.materialize_row()
    assert row["result_generation"] == 0
    assert row["status"] == "succeeded"
    assert harness.artifact_count() == 2


def test_claim_gate_blocks_materialize_until_clips_terminal(tmp_path):
    harness = Harness(tmp_path)
    harness.set_clip_status("clip-A", "pending")

    record = harness.repo.claim_stage("w1", T0, 60)
    # The non-terminal gif_clip is claimed first; materialize is skipped.
    assert record is not None
    assert record.stage_name == "gif_clip"

    harness.set_clip_status("clip-A", "succeeded")
    harness.conn.execute(
        "UPDATE task_stages SET status='pending' WHERE stage_id='stage-m1'"
    )
    harness.conn.commit()
    record = harness.repo.claim_stage(
        "w1", datetime(2026, 11, 14, 12, 1, 0, tzinfo=timezone.utc), 60
    )
    assert record is not None and record.stage_name == "materialize"


def test_claim_gate_requires_zero_clip_evidence(tmp_path):
    now = datetime.now(timezone.utc).isoformat()
    harness = Harness(tmp_path)
    # Remove the gif_clips: bare materialize without evidence must NOT be
    # claimable ("no gif_clip rows" alone never proves a zero result).
    harness.conn.execute(
        "DELETE FROM task_stages WHERE stage_name='gif_clip'"
    )
    harness.conn.commit()
    record = harness.repo.claim_stage("w1", T0, 60)
    assert record is None

    # With verified rank_dedup zero-clip evidence the stage is claimable.
    manifest_path = harness.tmp_path / "rank_manifest.json"
    manifest_path.write_text(json.dumps({"clip_count": 0, "clips": []}))
    artifact_id = make_artifact_id(
        stage_id="stage-rd", artifact_kind="rank_dedup_manifest",
        clip_id=None, normalized_path=str(manifest_path.as_posix()),
    )
    harness.conn.execute(
        "INSERT INTO task_artifacts (artifact_id, job_id, video_id, stage_name, "
        "clip_id, path, sha256, size_bytes, provenance_json, created_at, "
        "stage_id, artifact_kind) VALUES (?, 'job-1', 'video-1', 'rank_dedup', "
        "NULL, ?, 'a' * 1, 10, '{}', ?, 'stage-rd', 'rank_dedup_manifest')",
        (artifact_id, str(manifest_path), now),
    )
    harness.conn.execute(
        "UPDATE task_stages SET input_key=? WHERE stage_id='stage-m1'",
        (f"from:rank_dedup:{artifact_id}",),
    )
    harness.conn.commit()
    record = harness.repo.claim_stage(
        "w1", datetime(2026, 11, 14, 12, 2, 0, tzinfo=timezone.utc), 60
    )
    assert record is not None and record.stage_name == "materialize"


def test_new_generation_same_path_reregisters_after_invalidation(tmp_path):
    harness = Harness(tmp_path)
    adapter = harness.build_result_pair(tag="one")
    harness.worker._adapters["materialize"] = adapter
    assert harness.worker.run_once(now=T0) is True

    # Retry invalidates and removes the active registrations.
    harness.set_clip_status("clip-B", "needs_attention")
    harness.repo.append_command("job-1", "retry", {})
    advance_job(harness.repo, "job-1")

    # The new generation commits with the SAME artifact paths (same
    # artifact ids) because the old active registrations were removed.
    # The clip re-run completes first (simulated here) so the claim gate
    # releases the materialize stage.
    harness.set_clip_status("clip-B", "succeeded")
    adapter2 = harness.build_result_pair(tag="one")
    harness.worker._adapters["materialize"] = adapter2
    assert harness.worker.run_once(
        now=datetime(2026, 11, 14, 12, 5, 0, tzinfo=timezone.utc)
    ) is True
    row = harness.materialize_row()
    assert row["status"] == "succeeded"
    assert row["result_generation"] == 1
    generations = [r["generation"] for r in harness.snapshot_rows()]
    assert generations == [0, 1]


# ---------------------------------------------------------------------------
# P1 regression: a real retry clears the lease AND bumps the generation;
# an in-flight old execution must terminate instead of re-running.
# ---------------------------------------------------------------------------


class _CountingAdapter:
    def __init__(self, inner):
        self._inner = inner
        self.calls = 0

    @property
    def name(self):
        return self._inner.name

    @property
    def version(self):
        return self._inner.version

    def run(self, context):
        self.calls += 1
        return self._inner.run(context)


def _trigger_real_retry(harness) -> None:
    """Perform a genuine retry: failed clip + retry command consumed by
    advance_job, which clears the materialize lease and bumps generation."""
    harness.set_clip_status("clip-B", "needs_attention")
    harness.repo.append_command("job-1", "retry", {})
    advance_job(harness.repo, "job-1")


def test_real_retry_terminates_inflight_execution(tmp_path, monkeypatch):
    """A retry arriving mid-execution ends the stale run: the adapter is
    never invoked against the outdated context and nothing is committed."""
    harness = Harness(tmp_path)
    adapter = _CountingAdapter(harness.build_result_pair())
    harness.worker._adapters["materialize"] = adapter

    invalidated = {"n": 0}
    original_build = harness.worker._build_context

    def build_then_invalidate(stage):
        context = original_build(stage)
        if invalidated["n"] == 0:
            invalidated["n"] = 1
            _trigger_real_retry(harness)
        return context

    monkeypatch.setattr(harness.worker, "_build_context", build_then_invalidate)

    result = harness.worker.run_once(now=T0)
    assert result is True
    # The stale (g0) execution must have ended before running the adapter.
    assert adapter.calls == 0
    row = harness.materialize_row()
    assert row["result_generation"] == 1
    assert row["status"] == "pending"
    assert len(harness.snapshot_rows()) == 0
    assert harness.artifact_count() == 0
    failed = {
        r["kind"]
        for r in harness.conn.execute(
            "SELECT kind FROM task_events WHERE kind='stage.failed'"
        ).fetchall()
    }
    assert "stage.failed" not in failed


def test_recovery_after_real_retry_runs_current_generation_once(tmp_path):
    """A pre-retry recovery envelope is rejected; the fresh execution runs
    the adapter exactly once against the current generation and commits."""
    harness = Harness(tmp_path)
    adapter = _CountingAdapter(harness.build_result_pair())
    harness.worker._adapters["materialize"] = adapter

    # Crash-style: claim at g0 and persist the recovery envelope, then
    # abandon the lease before committing.
    record = harness.repo.claim_stage("w1", T0, 60)
    assert record is not None and record.stage_name == "materialize"
    context = harness.worker._build_context(record)
    from app.task_engine.stages import StageResult

    harness.worker._save_result(
        context.work_dir,
        StageResult(
            output_key="materialize", artifacts=adapter._inner._artifacts, metrics={}
        ),
        record,
    )
    # Real retry: lease cleared, generation bumped to 1.
    _trigger_real_retry(harness)
    # The clip re-run completes so the claim gate releases the stage.
    harness.set_clip_status("clip-B", "succeeded")

    worker2 = TaskWorker(
        harness.repo, worker_id="w2", adapters={"materialize": adapter},
        lease_seconds=60,
    )
    assert worker2.run_once(
        now=datetime(2026, 11, 14, 13, 0, 0, tzinfo=timezone.utc)
    ) is True
    # Exactly one adapter execution, against the CURRENT generation.
    assert adapter.calls == 1
    row = harness.materialize_row()
    assert row["status"] == "succeeded"
    assert row["result_generation"] == 1
    generations = [r["generation"] for r in harness.snapshot_rows()]
    assert generations == [1]


def test_blocked_materialize_does_not_hide_later_claimable_stage(tmp_path):
    """Many dependency-blocked materialize stages must not stop the worker
    from claiming a later executable stage."""
    now = datetime.now(timezone.utc).isoformat()
    harness = Harness(tmp_path)
    conn = harness.conn
    # 26 blocked materialize stages, each with a gif_clip sibling waiting
    # on a far-future retry (not claimable), all created BEFORE the
    # claimable clip at the end.
    future_retry_at = "2030-01-01T00:00:00.000000+00:00"
    for i in range(26):
        video_id = f"v-block-{i}"
        conn.execute(
            "INSERT INTO task_videos (video_id, job_id, path, fingerprint, "
            "status, created_at, updated_at) VALUES (?, 'job-1', ?, 'fp', "
            "'running', ?, ?)",
            (video_id, f"C:/x/{i}.mp4", now, now),
        )
        conn.execute(
            "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
            "input_key, status, attempt_count, retry_at, created_at, updated_at) "
            "VALUES (?, ?, 'gif_clip', ?, 'k', 'retry_wait', 1, ?, ?, ?)",
            (f"gc-b{i}", video_id, f"c{i}", future_retry_at, now, now),
        )
        conn.execute(
            "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
            "input_key, status, attempt_count, created_at, updated_at) "
            "VALUES (?, ?, 'materialize', NULL, 'from:gif_clip', 'pending', "
            "0, ?, ?)",
            (f"mat-b{i}", video_id, now, now),
        )
    # One claimable gif_clip created LAST.
    conn.execute(
        "INSERT INTO task_videos (video_id, job_id, path, fingerprint, "
        "status, created_at, updated_at) VALUES ('v-ok', 'job-1', 'C:/x/ok.mp4', "
        "'fp', 'running', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
        "input_key, status, attempt_count, created_at, updated_at) "
        "VALUES ('gc-ok', 'v-ok', 'gif_clip', 'okc', 'k', 'pending', 0, ?, ?)",
        (now, now),
    )
    conn.commit()

    record = harness.repo.claim_stage("w1", T0, 60)
    assert record is not None, "claimable stage hidden behind blocked materialize"
    assert record.stage_name == "gif_clip"
    assert record.stage_id == "gc-ok"
