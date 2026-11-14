"""Authorized status/result query tests (design §6.2/§6.3).

Covers durable results after media/export/work cleanup, partial
attention visibility, retry hiding, corrupt snapshots vs missing media,
authorization-before-lookup and pagination stability.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.task_engine.artifacts import make_artifact_id
from app.task_engine.execution_models import (
    ERROR_JOB_NOT_FOUND,
    AccessContext,
    ExecutionError,
)
from app.task_engine.orchestrator import advance_job
from app.task_engine.repository import TaskRepository
from app.task_engine.result_reader import JobResultReader
from app.task_engine.schema import connect_task_db
from app.task_engine.stages import StageResult
from app.task_engine.worker import TaskWorker

T0 = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)
NAMESPACE = "ns-a"


class QueryHarness:
    """Two-video job whose materialize results are committed by workers."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.conn = connect_task_db(tmp_path / "db.sqlite")
        self.repo = TaskRepository(self.conn)
        self.now_iso = datetime.now(timezone.utc).isoformat()
        self.export_base = tmp_path / "export"
        self.work_base = tmp_path / "work"
        self.source_dir = tmp_path / "src"
        self.source_dir.mkdir(parents=True, exist_ok=True)
        self.conn.execute(
            "INSERT INTO task_jobs (job_id, directory, directory_key, config_json, "
            "status, initialization_state, created_at, updated_at) "
            "VALUES ('job-1', ?, ?, ?, 'running', 'complete', ?, ?)",
            (
                str(self.source_dir),
                str(self.source_dir),
                json.dumps(
                    {
                        "task_work_dir": str(self.work_base),
                        "export_base_dir": str(self.export_base),
                    }
                ),
                self.now_iso,
                self.now_iso,
            ),
        )
        self.videos: dict[str, dict] = {}
        video_paths = []
        for video_id, name in (("video-1", "one.mp4"), ("video-2", "two.mp4")):
            path = self.source_dir / name
            path.write_bytes(b"fake-video-" + name.encode())
            video_paths.append(str(path))
            self.videos[video_id] = {"path": path, "name": name}
        # Register the scope BEFORE the submission records reference it.
        from app.task_engine.execution_scopes import register_scope
        from app.task_engine.execution_models import ScopeSnapshot

        register_scope(
            self.repo,
            ScopeSnapshot(
                namespace=NAMESPACE,
                scope_id="scope-1",
                scope_revision=1,
                directory=str(self.source_dir),
                video_paths=tuple(video_paths),
                extensions=(".mp4",),
                base_config={
                    "adaptive": {"max_output": 7, "clear_output_dir": True},
                    "task_work_dir": str(self.work_base),
                    "export_base_dir": str(self.export_base),
                },
                max_output_per_video=7,
            ),
        )
        for video_id, name in (("video-1", "one.mp4"), ("video-2", "two.mp4")):
            path = self.videos[video_id]["path"]
            self.conn.execute(
                "INSERT INTO task_videos (video_id, job_id, path, fingerprint, "
                "status, created_at, updated_at) VALUES (?, 'job-1', ?, 'fp', "
                "'running', ?, ?)",
                (video_id, str(path), self.now_iso, self.now_iso),
            )
        # One durable submission record per job (job_id is UNIQUE).
        self.conn.execute(
            "INSERT INTO task_submission_requests (namespace, request_key, "
            "operation_id, request_digest, scope_id, scope_revision, "
            "normalized_request_json, input_contract_version, job_id, created_at) "
            "VALUES (?, 'rk-1', 'op-1', 'dg', 'scope-1', 1, '{}', 1, 'job-1', ?)",
            (NAMESPACE, self.now_iso),
        )
        self.conn.commit()

    # -- builders ---------------------------------------------------------

    def commit_materialize(self, video_id: str, *, clip_id: str = "clip-1",
                           tag: str = "one") -> None:
        """Commit a valid v1 snapshot for the video via the worker path."""
        formal_dir = self.export_base / "adaptive_test" / video_id
        formal_dir.mkdir(parents=True, exist_ok=True)
        work_dir = self.work_base / "materialize" / f"stage-{video_id}"
        work_dir.mkdir(parents=True, exist_ok=True)

        gif = formal_dir / f"{clip_id}-{tag}.gif"
        gif.write_bytes(b"GIF89a-" + tag.encode())
        result_doc = {
            "schema_version": 1,
            "stage": "materialize",
            "video_name": video_id,
            "video_path": str(self.videos[video_id]["path"]),
            "formal_export_dir": str(formal_dir),
            "gif_count": 1,
            "succeeded": [
                {
                    "clip_id": clip_id,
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
            "formal_export_dir": str(formal_dir),
            "output_key": "materialize",
        }
        result_path = work_dir / "video_result.json"
        manifest_path = work_dir / "materialize_manifest.json"
        result_bytes = json.dumps(result_doc).encode("utf-8")
        manifest_bytes = json.dumps(manifest_doc).encode("utf-8")
        result_path.write_bytes(result_bytes)
        manifest_path.write_bytes(manifest_bytes)

        self.conn.execute(
            "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
            "input_key, status, attempt_count, lease_owner, created_at, updated_at) "
            "VALUES (?, ?, 'materialize', NULL, 'from:gif_clip', 'leased', 1, 'w1', ?, ?)",
            (f"stage-{video_id}", video_id, self.now_iso, self.now_iso),
        )
        self.conn.commit()

        refs = (
            self._ref(f"stage-{video_id}", result_path, "result", result_bytes),
            self._ref(f"stage-{video_id}", manifest_path, "materialize_manifest", manifest_bytes),
        )
        self.repo.complete_stage_with_artifacts(
            f"stage-{video_id}", "w1", "materialize", refs,
            expected_generation=0,
            result_snapshot=_prepare_snapshot(
                f"stage-{video_id}", refs, self,
            ),
        )

    def _ref(self, stage_id: str, path: Path, kind: str, content: bytes):
        from app.task_engine.models import ArtifactRef

        video_id = self.conn.execute(
            "SELECT video_id FROM task_stages WHERE stage_id=?", (stage_id,)
        ).fetchone()["video_id"]
        return ArtifactRef(
            artifact_id=make_artifact_id(
                stage_id=stage_id, artifact_kind=kind, clip_id=None,
                normalized_path=str(path.as_posix()),
            ),
            job_id="job-1",
            video_id=video_id,
            stage_name="materialize",
            clip_id=None,
            path=str(path),
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            provenance_json="{}",
            stage_id=stage_id,
            artifact_kind=kind,
        )

    def _context(self, stage_id, refs):
        from app.task_engine.result_snapshots import prepare_result_snapshot
        from app.task_engine.stages import StageContext
        from app.task_engine.models import StageRecord

        video_id = self.conn.execute(
            "SELECT video_id FROM task_stages WHERE stage_id=?", (stage_id,)
        ).fetchone()["video_id"]
        stage = StageRecord(
            stage_id=stage_id, video_id=video_id, stage_name="materialize",
            clip_id=None, status="leased", attempt_count=1,
        )
        context = StageContext(
            job_id="job-1",
            video_id=video_id,
            video_path=self.videos[video_id]["path"],
            clip_id=None,
            input_key="from:gif_clip",
            work_dir=self.work_base / "materialize" / stage_id,
            config={"export_base_dir": str(self.export_base)},
            stage_id=stage_id,
        )
        return prepare_result_snapshot(stage, refs, "succeeded", context=context)

    def service(self):
        from app.task_engine.execution_service import TaskExecutionService

        return TaskExecutionService(self.repo)

    def access(self, *, scopes=("scope-1",), namespace=NAMESPACE):
        return AccessContext(
            namespace=namespace, allowed_scope_ids=frozenset(scopes)
        )


def _prepare_snapshot(stage_id, refs, harness):
    return harness._context(stage_id, refs)


def _authorized_access():
    return AccessContext(namespace=NAMESPACE, allowed_scope_ids=frozenset({"scope-1"}))


# ---------------------------------------------------------------------------
# Durable results
# ---------------------------------------------------------------------------


def test_results_survive_media_export_and_work_cleanup(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    harness.commit_materialize("video-2", tag="two")
    # Full completion: succeeded job + every selected video has a valid
    # current snapshot.
    harness.conn.execute(
        "UPDATE task_jobs SET status='succeeded' WHERE job_id='job-1'"
    )
    harness.conn.commit()
    service = harness.service()
    access = _authorized_access()

    before = service.get_job_results("job-1", access)
    assert before.total == 2
    assert before.results_complete is True
    assert before.job_status == "succeeded"
    assert before.items[0].candidate_id is None
    assert before.items[0].file_available is True

    # Delete source videos, the whole export dir and the work dir —
    # everything inside the temporary test root.
    shutil.rmtree(harness.export_base)
    shutil.rmtree(harness.work_base)
    for info in harness.videos.values():
        Path(info["path"]).unlink()

    after = service.get_job_results("job-1", access)
    assert after.total == before.total
    assert all(item.file_available is False for item in after.items)
    assert after.job_status == "succeeded"
    assert after.results_complete is True  # metadata integrity intact
    assert after.result_snapshot_id == before.result_snapshot_id


def test_partial_attention_results_visible(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    # video-2 materialize exists but is pending (retry in progress).
    harness.conn.execute(
        "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
        "input_key, status, attempt_count, created_at, updated_at) "
        "VALUES ('stage-video-2', 'video-2', 'materialize', NULL, 'from:gif_clip', "
        "'pending', 0, ?, ?)",
        (harness.now_iso, harness.now_iso),
    )
    harness.conn.commit()

    page = harness.service().get_job_results("job-1", _authorized_access())
    assert page.total == 1
    assert all(item.video_id == "video-1" for item in page.items)
    assert page.results_complete is False


def test_retry_hides_only_affected_video(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    harness.commit_materialize("video-2", tag="two")
    service = harness.service()
    access = _authorized_access()

    before = service.get_job_results("job-1", access)
    assert before.total == 2

    # Give video-2 a failed gif_clip, then retry: only video-2's
    # materialize is invalidated and hidden.
    harness.conn.execute(
        "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
        "input_key, status, attempt_count, created_at, updated_at) "
        "VALUES ('gc-v2', 'video-2', 'gif_clip', 'c2', 'k', 'needs_attention', 1, ?, ?)",
        (harness.now_iso, harness.now_iso),
    )
    harness.conn.commit()
    harness.repo.append_command("job-1", "retry", {})
    advance_job(harness.repo, "job-1")

    during = service.get_job_results("job-1", access)
    assert during.total == 1
    assert during.items[0].video_id == "video-1"
    assert during.results_complete is False
    assert during.result_snapshot_id != before.result_snapshot_id

    video2_stage = harness.conn.execute(
        "SELECT result_generation, status FROM task_stages WHERE stage_id='stage-video-2'"
    ).fetchone()
    assert video2_stage["result_generation"] == 1
    assert video2_stage["status"] == "pending"
    # video-1 untouched.
    video1_stage = harness.conn.execute(
        "SELECT result_generation, status FROM task_stages WHERE stage_id='stage-video-1'"
    ).fetchone()
    assert video1_stage["result_generation"] == 0
    assert video1_stage["status"] == "succeeded"


# ---------------------------------------------------------------------------
# Corruption, missing media, stat refusal, legacy fallback
# ---------------------------------------------------------------------------


def test_corrupt_snapshot_is_not_missing_media(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    # Corrupt the stored blob without touching the recorded hash.
    harness.conn.execute(
        "UPDATE task_result_snapshots SET result_bytes=x'7b2262726f6b656e223a31' "
        "WHERE stage_id='stage-video-1'"
    )
    harness.conn.commit()

    page = harness.service().get_job_results("job-1", _authorized_access())
    codes = {issue["code"] for issue in page.issues}
    assert "RESULT_INTEGRITY_ERROR" in codes
    assert page.total == 0
    assert page.results_complete is False
    assert page.job_status == "running"  # job status preserved


def test_corrupt_manifest_snapshot_is_integrity_error(tmp_path):
    """A damaged manifest must fail verification, never stay 'verified'."""
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    harness.conn.execute(
        "UPDATE task_result_snapshots SET manifest_bytes=x'7b2262726f6b656e223a31' "
        "WHERE stage_id='stage-video-1'"
    )
    harness.conn.commit()

    page = harness.service().get_job_results("job-1", _authorized_access())
    codes = {issue["code"] for issue in page.issues}
    assert "RESULT_INTEGRITY_ERROR" in codes
    assert page.total == 0
    assert all(item.integrity != "verified" for item in page.items)
    assert page.results_complete is False
    assert page.job_status == "running"


def test_manifest_count_drift_reported_as_integrity_error(tmp_path):
    """Stored bytes whose manifest counts disagree with the result are a
    cross-file integrity error, even though each hash matches its record."""
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    row = harness.conn.execute(
        "SELECT result_bytes, manifest_bytes FROM task_result_snapshots "
        "WHERE stage_id='stage-video-1'"
    ).fetchone()
    result_doc = json.loads(bytes(row["result_bytes"]).decode("utf-8"))
    manifest_doc = json.loads(bytes(row["manifest_bytes"]).decode("utf-8"))
    manifest_doc["gif_count"] = 999
    import hashlib as _hashlib

    new_manifest = json.dumps(manifest_doc).encode("utf-8")
    harness.conn.execute(
        "UPDATE task_result_snapshots SET manifest_bytes=?, manifest_sha256=?, "
        "manifest_size=? WHERE stage_id='stage-video-1'",
        (
            new_manifest,
            _hashlib.sha256(new_manifest).hexdigest(),
            len(new_manifest),
        ),
    )
    harness.conn.commit()

    page = harness.service().get_job_results("job-1", _authorized_access())
    codes = {issue["code"] for issue in page.issues}
    assert "RESULT_INTEGRITY_ERROR" in codes
    assert page.total == 0


def test_missing_snapshot_strict_job_reports_unavailable(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    # The original JSON files still exist on disk — a strict job must NOT
    # fall back to them.
    harness.conn.execute("DELETE FROM task_result_snapshots")
    harness.conn.commit()
    page = harness.service().get_job_results("job-1", _authorized_access())
    codes = {issue["code"] for issue in page.issues}
    assert "RESULT_UNAVAILABLE" in codes
    assert page.total == 0


def test_missing_media_keeps_results_complete(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    # Delete the formal GIF itself (media gone, metadata durable).
    formal_gif = harness.export_base / "adaptive_test" / "video-1" / "clip-1-one.gif"
    formal_gif.unlink()
    page = harness.service().get_job_results("job-1", _authorized_access())
    assert page.total == 1
    assert page.items[0].file_available is False
    assert page.results_complete is False  # video-2 still has no snapshot
    assert page.issues == ()


def test_cumulative_64mib_limit_enforced_across_videos(
    tmp_path, monkeypatch
):
    """Individually legal snapshots that jointly exceed the 64 MiB per-job
    cumulative limit stop loading before any oversized blob is read — the
    rejected fifth blob must never enter Python memory."""
    harness = QueryHarness(tmp_path)
    conn = harness.conn
    export_root = harness.export_base / "adaptive_test"

    # Five videos, each with a legal (<16 MiB per file) snapshot pair whose
    # combined size exceeds the 64 MiB per-job cumulative limit.
    for i in (3, 4, 5):
        video_id = f"video-{i}"
        video_path = harness.source_dir / f"{i}.mp4"
        video_path.write_bytes(b"pad-video")
        conn.execute(
            "INSERT INTO task_videos (video_id, job_id, path, fingerprint, "
            "status, created_at, updated_at) VALUES (?, 'job-1', ?, 'fp', "
            "'running', ?, ?)",
            (video_id, str(video_path), harness.now_iso, harness.now_iso),
        )

    padding = "x" * (14 * 1024 * 1024)
    for video_id in ("video-1", "video-2", "video-3", "video-4", "video-5"):
        gif = export_root / video_id / "c.gif"
        gif.parent.mkdir(parents=True, exist_ok=True)
        gif.write_bytes(b"GIF89a-pad")
        result_doc = {
            "schema_version": 1,
            "stage": "materialize",
            "video_name": video_id,
            "video_path": str(harness.videos.get(video_id, {"path": ""})["path"]),
            "formal_export_dir": str(export_root / video_id),
            "gif_count": 1,
            "succeeded": [
                {
                    "clip_id": f"c-{video_id}",
                    "formal_path": str(gif),
                    "sha256": hashlib.sha256(gif.read_bytes()).hexdigest(),
                    "start_ts": 0.0,
                    "end_ts": 1.0,
                    "gif_name": "c.gif",
                    "size_bytes": gif.stat().st_size,
                }
            ],
            "failed": [],
            "cancelled": [],
            "gif_clip_terminal_statuses": [],
            # Legal metadata padding that stays under the 16 MiB per-file
            # cap while pushing the per-job total over 64 MiB.
            "padding": padding,
        }
        manifest_doc = {
            "schema_version": 1,
            "stage": "materialize",
            "gif_count": 1,
            "failed_count": 0,
            "cancelled_count": 0,
            "formal_export_dir": str(export_root / video_id),
            "output_key": "materialize",
        }
        result_bytes = json.dumps(result_doc).encode("utf-8")
        manifest_bytes = json.dumps(manifest_doc).encode("utf-8")
        assert len(result_bytes) <= 16 * 1024 * 1024
        conn.execute(
            "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
            "input_key, status, attempt_count, created_at, updated_at) "
            "VALUES (?, ?, 'materialize', NULL, 'from:gif_clip', 'succeeded', "
            "1, ?, ?)",
            (f"stage-{video_id}", video_id, harness.now_iso, harness.now_iso),
        )
        conn.execute(
            "INSERT INTO task_result_snapshots (stage_id, generation, job_id, "
            "video_id, result_bytes, result_sha256, result_size, "
            "manifest_bytes, manifest_sha256, manifest_size, format_version, "
            "outcome, created_at) VALUES (?, 0, 'job-1', ?, ?, ?, ?, ?, ?, ?, "
            "1, 'succeeded', ?)",
            (
                f"stage-{video_id}",
                video_id,
                result_bytes,
                hashlib.sha256(result_bytes).hexdigest(),
                len(result_bytes),
                manifest_bytes,
                hashlib.sha256(manifest_bytes).hexdigest(),
                len(manifest_bytes),
                harness.now_iso,
            ),
        )
    conn.commit()

    # Observation: count blob loads through the reader's load seam.
    import app.task_engine.result_reader as reader_mod

    loaded = {"blobs": 0, "bytes": 0}
    original_load = reader_mod._load_snapshot_blobs

    def _counting_load(conn, stage_id, generation):
        row = original_load(conn, stage_id, generation)
        if row is not None:
            loaded["blobs"] += 1
            loaded["bytes"] += len(row["result_bytes"]) + len(
                row["manifest_bytes"]
            )
        return row

    monkeypatch.setattr(reader_mod, "_load_snapshot_blobs", _counting_load)

    page = harness.service().get_job_results("job-1", _authorized_access())
    # Four videos load (4 x ~14 MiB < 64 MiB); the fifth exceeds the
    # cumulative cap and is skipped WITHOUT loading its blobs.
    assert page.total == 4
    codes = {issue["code"] for issue in page.issues}
    assert "RESULT_TOO_LARGE" in codes
    skipped = [i for i in page.issues if i["code"] == "RESULT_TOO_LARGE"]
    assert skipped and skipped[0].get("video_id") == "video-2"
    assert page.results_complete is False
    assert page.job_status == "running"

    # The rejected fifth blob must never have been loaded: exactly four
    # seam loads, and the total observed bytes stay under the 64 MiB cap.
    assert loaded["blobs"] == 4, (
        f"expected 4 blob loads, got {loaded['blobs']}"
    )
    assert loaded["bytes"] <= 64 * 1024 * 1024
    assert loaded["bytes"] < 5 * (14 * 1024 * 1024 + 1024)


def test_media_stat_refusal_lists_issue(tmp_path, monkeypatch):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")

    import app.task_engine.result_reader as reader_mod

    def _refuse(path):
        raise PermissionError(f"stat refused: {path}")

    monkeypatch.setattr(reader_mod, "_stat_file", _refuse)
    page = harness.service().get_job_results("job-1", _authorized_access())
    assert page.items[0].file_available is False
    assert any(
        issue["code"] == "RESULT_UNAVAILABLE" for issue in page.issues
    )


def test_legacy_fallback_and_missing_legacy_file(tmp_path):
    harness = QueryHarness(tmp_path)
    # Legacy job (no submission record): a succeeded materialize with a
    # registered result artifact is readable via the internal fallback.
    harness.conn.execute(
        "UPDATE task_jobs SET initialization_state='legacy' WHERE job_id='job-1'"
    )
    harness.conn.execute("DELETE FROM task_submission_requests")
    harness.conn.execute(
        "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
        "input_key, status, attempt_count, created_at, updated_at) "
        "VALUES ('stage-video-1', 'video-1', 'materialize', NULL, 'from:gif_clip', "
        "'succeeded', 1, ?, ?)",
        (harness.now_iso, harness.now_iso),
    )
    harness.conn.commit()

    reader = JobResultReader(harness.repo)
    # No registered artifact yet -> RESULT_UNAVAILABLE.
    page = reader.read("job-1")
    assert any(i["code"] == "RESULT_UNAVAILABLE" for i in page.issues)

    # Register a legacy v0 result file -> legacy_unverified items.
    formal_dir = harness.export_base / "legacy" / "video-1"
    formal_dir.mkdir(parents=True, exist_ok=True)
    gif = formal_dir / "old.gif"
    gif.write_bytes(b"GIF89a-legacy")
    legacy_doc = {
        "video_name": "video-1",
        "video_path": str(harness.videos["video-1"]["path"]),
        "formal_export_dir": str(formal_dir),
        "gif_count": 1,
        "succeeded": [
            {
                "clip_id": "clip-legacy",
                "formal_path": str(gif),
                "sha256": hashlib.sha256(gif.read_bytes()).hexdigest(),
                "start_ts": 0.0,
                "end_ts": 3.0,
                "gif_name": "old.gif",
            }
        ],
        "failed": [],
        "cancelled": [],
        "gif_clip_terminal_statuses": [],
    }
    result_path = harness.work_base / "legacy_result.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(legacy_doc))
    harness.conn.execute(
        "INSERT INTO task_artifacts (artifact_id, job_id, video_id, stage_name, "
        "clip_id, path, sha256, size_bytes, provenance_json, created_at, "
        "stage_id, artifact_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            make_artifact_id(
                stage_id="stage-video-1", artifact_kind="result", clip_id=None,
                normalized_path=str(result_path.as_posix()),
            ),
            "job-1", "video-1", "materialize", None, str(result_path),
            hashlib.sha256(result_path.read_bytes()).hexdigest(),
            result_path.stat().st_size, "{}", harness.now_iso,
            "stage-video-1", "result",
        ),
    )
    harness.conn.commit()

    page = reader.read("job-1")
    assert page.total == 1
    assert page.items[0].integrity == "legacy_unverified"
    assert page.items[0].size_bytes is None  # legacy v0 entries have no size
    assert page.items[0].file_available is True

    # Deleting the legacy file -> RESULT_UNAVAILABLE again.
    result_path.unlink()
    page = reader.read("job-1")
    assert any(i["code"] == "RESULT_UNAVAILABLE" for i in page.issues)


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


def test_authorization_precedes_lookup(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1")
    service = harness.service()

    # Unknown job.
    with pytest.raises(ExecutionError) as exc:
        service.get_job_results("nope", _authorized_access())
    assert exc.value.code == ERROR_JOB_NOT_FOUND
    assert exc.value.details == {}

    # Other namespace.
    with pytest.raises(ExecutionError) as exc:
        service.get_job_results(
            "job-1",
            AccessContext(namespace="ns-b", allowed_scope_ids=frozenset({"scope-1"})),
        )
    assert exc.value.code == ERROR_JOB_NOT_FOUND

    # Revoked scope.
    with pytest.raises(ExecutionError) as exc:
        service.get_job_results(
            "job-1", AccessContext(namespace=NAMESPACE, allowed_scope_ids=frozenset())
        )
    assert exc.value.code == ERROR_JOB_NOT_FOUND

    # Authorized status query works.
    view = service.get_job_status("job-1", _authorized_access())
    assert view.job_id == "job-1"
    assert view.progress.job_initialized is True
    assert view.known_stage_count == 1
    assert view.stage_status_counts.get("succeeded") == 1

    # Status follows the same authorization rules.
    with pytest.raises(ExecutionError):
        service.get_job_status(
            "job-1",
            AccessContext(namespace="ns-b", allowed_scope_ids=frozenset({"scope-1"})),
        )


def test_pagination_snapshot_changes(tmp_path):
    harness = QueryHarness(tmp_path)
    harness.commit_materialize("video-1", clip_id="clip-1", tag="a")
    harness.commit_materialize("video-2", tag="b")

    service = harness.service()
    access = _authorized_access()

    page1 = service.get_job_results("job-1", access, limit=1, offset=0)
    assert page1.total == 2
    assert len(page1.items) == 1
    assert page1.next_offset == 1
    page2 = service.get_job_results("job-1", access, limit=1, offset=1)
    assert len(page2.items) == 1
    assert page2.next_offset is None
    # Stable ordering by (video_id, start_ts, clip_id).
    assert page1.items[0].video_id <= page2.items[0].video_id
    all_items = service.get_job_results("job-1", access, limit=100)
    ids = [(i.video_id, i.start_ts, i.clip_id) for i in all_items.items]
    assert ids == sorted(ids)

    # Pagination stays within the 100 cap.
    capped = service.get_job_results("job-1", access, limit=500)
    assert capped.limit == 100
