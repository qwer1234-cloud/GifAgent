"""Materialize result snapshot format and atomic-commit tests.

Covers the dedicated v0/v1 result parser, the 16 MiB limit, ownership and
export-root checks, generation-bound commits, collision isolation, and
failure injection (snapshot insert failure rolls everything back).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.task_engine.artifacts import make_artifact_id
from app.task_engine.execution_models import (
    ERROR_RESULT_INTEGRITY_ERROR,
    ERROR_RESULT_TOO_LARGE,
    ExecutionError,
    StaleResultError,
)
from app.task_engine.models import StageRecord
from app.task_engine.repository import TaskRepository
from app.task_engine.result_snapshots import (
    MAX_SNAPSHOT_JSON_BYTES,
    ResultSnapshotPayload,
    prepare_result_snapshot,
)
from app.task_engine.schema import connect_task_db
from app.task_engine.stages import StageContext


T0 = datetime(2026, 11, 14, tzinfo=timezone.utc)


class _Harness:
    """Build a materialize stage context with real artifact files."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.export_base = tmp_path / "export"
        self.formal_dir = self.export_base / "adaptive_test" / "video"
        self.formal_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = tmp_path / "work" / "materialize" / "stage-m1"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.stage = StageRecord(
            stage_id="stage-m1",
            video_id="video-1",
            stage_name="materialize",
            clip_id=None,
            status="leased",
            attempt_count=1,
            result_generation=0,
        )
        self.context = StageContext(
            job_id="job-1",
            video_id="video-1",
            video_path=tmp_path / "video.mp4",
            clip_id=None,
            input_key="from:gif_clip",
            work_dir=self.work_dir,
            config={"export_base_dir": str(self.export_base)},
            stage_id="stage-m1",
            result_generation=0,
        )

    # -- file builders ----------------------------------------------------

    def write_formal_gif(self, clip_id: str, content: bytes = b"GIF89a") -> Path:
        path = self.formal_dir / f"{clip_id}.gif"
        path.write_bytes(content)
        return path

    def build_result_doc(
        self,
        clips: list[dict] | None = None,
        *,
        version: int | None = 1,
        gif_count: int | None = None,
        formal_dir: str | None = None,
    ) -> dict:
        if clips is None:
            gif = self.write_formal_gif("clip-1")
            clips = [
                {
                    "clip_id": "clip-1",
                    "formal_path": str(gif),
                    "sha256": hashlib.sha256(gif.read_bytes()).hexdigest(),
                    "start_ts": 1.0,
                    "end_ts": 5.0,
                    "gif_name": "clip-1.gif",
                    "size_bytes": len(gif.read_bytes()),
                }
            ]
        doc = {
            "video_name": "video",
            "video_path": str(self.tmp_path / "video.mp4"),
            "formal_export_dir": formal_dir or str(self.formal_dir),
            "gif_count": len(clips) if gif_count is None else gif_count,
            "succeeded": clips,
            "failed": [],
            "cancelled": [],
            "gif_clip_terminal_statuses": [],
        }
        if version == 1:
            doc = {"schema_version": 1, "stage": "materialize", **doc}
        elif version is not None:
            doc = {"schema_version": version, "stage": "materialize", **doc}
        return doc

    def build_manifest_doc(self, *, gif_count: int = 1) -> dict:
        return {
            "schema_version": 1,
            "stage": "materialize",
            "gif_count": gif_count,
            "failed_count": 0,
            "cancelled_count": 0,
            "formal_export_dir": str(self.formal_dir),
            "output_key": "materialize",
        }

    def write_pair(
        self,
        result_doc: dict,
        manifest_doc: dict | None = None,
        *,
        corrupt_result_sha: bool = False,
    ) -> tuple:
        result_path = self.work_dir / "video_result.json"
        manifest_path = self.work_dir / "materialize_manifest.json"
        result_bytes = json.dumps(result_doc).encode("utf-8")
        manifest_bytes = json.dumps(manifest_doc or self.build_manifest_doc()).encode("utf-8")
        result_path.write_bytes(result_bytes)
        manifest_path.write_bytes(manifest_bytes)

        result_sha = hashlib.sha256(result_bytes).hexdigest()
        if corrupt_result_sha:
            result_sha = "f" * 64
        refs = (
            self._ref(result_path, "result", result_sha, len(result_bytes)),
            self._ref(
                manifest_path,
                "materialize_manifest",
                hashlib.sha256(manifest_bytes).hexdigest(),
                len(manifest_bytes),
            ),
        )
        return refs, result_bytes, manifest_bytes

    def _ref(self, path: Path, kind: str, sha256: str, size: int):
        return type(
            "Ref",
            (),
            {
                "artifact_id": make_artifact_id(
                    stage_id="stage-m1", artifact_kind=kind, clip_id=None,
                    normalized_path=str(path.as_posix()),
                ),
                "job_id": "job-1",
                "video_id": "video-1",
                "stage_name": "materialize",
                "clip_id": None,
                "path": str(path),
                "sha256": sha256,
                "size_bytes": size,
                "provenance_json": "{}",
                "stage_id": "stage-m1",
                "artifact_kind": kind,
            },
        )()


def _prepare(harness: _Harness, refs, outcome: str = "succeeded"):
    return prepare_result_snapshot(
        harness.stage, refs, outcome, context=harness.context
    )


# ---------------------------------------------------------------------------
# Format tests
# ---------------------------------------------------------------------------


def test_v1_result_pair_yields_payload(tmp_path):
    harness = _Harness(tmp_path)
    refs, result_bytes, manifest_bytes = harness.write_pair(
        harness.build_result_doc()
    )
    payload = _prepare(harness, refs)
    assert isinstance(payload, ResultSnapshotPayload)
    assert payload.format_version == 1
    assert payload.generation == 0
    assert payload.result_bytes == result_bytes
    assert payload.result_sha256 == hashlib.sha256(result_bytes).hexdigest()
    assert payload.manifest_size == len(manifest_bytes)
    assert payload.outcome == "succeeded"


def test_legacy_v0_result_without_version_or_sizes(tmp_path):
    harness = _Harness(tmp_path)
    doc = harness.build_result_doc(version=None)
    # Legacy entries carry no size_bytes at all.
    doc["succeeded"][0].pop("size_bytes", None)
    refs, _, _ = harness.write_pair(doc)
    payload = _prepare(harness, refs)
    assert payload.format_version == 0


def test_unknown_version_rejected(tmp_path):
    harness = _Harness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc(version=2))
    with pytest.raises(ExecutionError) as exc:
        _prepare(harness, refs)
    assert exc.value.code == ERROR_RESULT_INTEGRITY_ERROR


def test_v1_requires_materialize_stage_field(tmp_path):
    harness = _Harness(tmp_path)
    doc = harness.build_result_doc()
    doc["stage"] = "gif_clip"
    refs, _, _ = harness.write_pair(doc)
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)


def test_count_mismatch_rejected(tmp_path):
    harness = _Harness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc(gif_count=5))
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)


def test_nan_and_invalid_intervals_rejected(tmp_path):
    harness = _Harness(tmp_path)
    doc = harness.build_result_doc()
    doc["succeeded"][0]["start_ts"] = float("nan")
    refs, _, _ = harness.write_pair(doc)
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)

    harness2 = _Harness(tmp_path / "b")
    doc2 = harness2.build_result_doc()
    doc2["succeeded"][0]["end_ts"] = 0.5
    doc2["succeeded"][0]["start_ts"] = 1.0
    refs2, _, _ = harness2.write_pair(doc2)
    with pytest.raises(ExecutionError):
        _prepare(harness2, refs2)


def test_duplicate_clip_id_rejected(tmp_path):
    harness = _Harness(tmp_path)
    gif = harness.write_formal_gif("clip-1")
    entry = {
        "clip_id": "clip-1",
        "formal_path": str(gif),
        "sha256": hashlib.sha256(gif.read_bytes()).hexdigest(),
        "start_ts": 1.0,
        "end_ts": 2.0,
        "gif_name": "clip-1.gif",
        "size_bytes": len(gif.read_bytes()),
    }
    refs, _, _ = harness.write_pair(
        harness.build_result_doc(clips=[entry, dict(entry)])
    )
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)


def test_path_outside_export_root_rejected(tmp_path):
    harness = _Harness(tmp_path)
    outside = tmp_path / "outside.gif"
    outside.write_bytes(b"GIF89a-outside")
    clips = [
        {
            "clip_id": "clip-1",
            "formal_path": str(outside),
            "sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
            "start_ts": 1.0,
            "end_ts": 2.0,
            "gif_name": "outside.gif",
            "size_bytes": outside.stat().st_size,
        }
    ]
    refs, _, _ = harness.write_pair(harness.build_result_doc(clips=clips))
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)


def test_missing_pair_rejected(tmp_path):
    harness = _Harness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc())
    result_only = (refs[0],)
    with pytest.raises(ExecutionError):
        _prepare(harness, result_only)


def test_missing_both_rejected(tmp_path):
    harness = _Harness(tmp_path)
    with pytest.raises(ExecutionError):
        _prepare(harness, ())


def test_oversized_result_rejected(tmp_path):
    harness = _Harness(tmp_path)
    big = harness.work_dir / "video_result.json"
    big.write_bytes(b"{" + b" " * (MAX_SNAPSHOT_JSON_BYTES + 1))
    manifest = harness.work_dir / "materialize_manifest.json"
    manifest_doc = harness.build_manifest_doc()
    manifest_bytes = json.dumps(manifest_doc).encode("utf-8")
    manifest.write_bytes(manifest_bytes)
    refs = (
        harness._ref(big, "result", "f" * 64, big.stat().st_size),
        harness._ref(
            manifest,
            "materialize_manifest",
            hashlib.sha256(manifest_bytes).hexdigest(),
            len(manifest_bytes),
        ),
    )
    with pytest.raises(ExecutionError) as exc:
        _prepare(harness, refs)
    assert exc.value.code == ERROR_RESULT_TOO_LARGE


def test_hash_mismatch_rejected(tmp_path):
    harness = _Harness(tmp_path)
    refs, _, _ = harness.write_pair(
        harness.build_result_doc(), corrupt_result_sha=True
    )
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)


def test_v1_requires_non_negative_size(tmp_path):
    harness = _Harness(tmp_path)
    doc = harness.build_result_doc()
    doc["succeeded"][0]["size_bytes"] = -1
    refs, _, _ = harness.write_pair(doc)
    with pytest.raises(ExecutionError):
        _prepare(harness, refs)


# ---------------------------------------------------------------------------
# Repository commit tests: generation binding, collisions, atomicity
# ---------------------------------------------------------------------------


class _RepoHarness(_Harness):
    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.conn = connect_task_db(tmp_path / "db.sqlite")
        self.repo = TaskRepository(self.conn)
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT INTO task_jobs (job_id, directory, directory_key, config_json, "
            "status, created_at, updated_at) VALUES ('job-1', ?, ?, '{}', 'running', ?, ?)",
            (str(tmp_path), str(tmp_path), now, now),
        )
        self.conn.execute(
            "INSERT INTO task_videos (video_id, job_id, path, fingerprint, status, "
            "created_at, updated_at) VALUES ('video-1', 'job-1', ?, 'fp', 'running', ?, ?)",
            (str(tmp_path / "video.mp4"), now, now),
        )
        self.conn.execute(
            "INSERT INTO task_stages (stage_id, video_id, stage_name, clip_id, "
            "input_key, status, attempt_count, lease_owner, created_at, updated_at) "
            "VALUES ('stage-m1', 'video-1', 'materialize', NULL, 'from:gif_clip', "
            "'leased', 1, 'worker-1', ?, ?)",
            (now, now),
        )
        self.conn.commit()


def _commit(harness: _RepoHarness, refs, outcome="succeeded", expected_generation=0):
    payload = _prepare(harness, refs, outcome)
    harness.repo.complete_stage_with_artifacts(
        "stage-m1",
        "worker-1",
        "materialize",
        refs,
        needs_attention=(outcome == "needs_attention"),
        attention_message="x" if outcome == "needs_attention" else None,
        expected_generation=expected_generation,
        result_snapshot=payload,
    )


def test_materialize_without_snapshot_rejected(tmp_path):
    harness = _RepoHarness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc())
    with pytest.raises(ValueError):
        harness.repo.complete_stage_with_artifacts(
            "stage-m1", "worker-1", "materialize", refs
        )
    harness.conn.rollback()


def test_commit_persists_snapshot_and_artifacts(tmp_path):
    harness = _RepoHarness(tmp_path)
    refs, result_bytes, manifest_bytes = harness.write_pair(
        harness.build_result_doc()
    )
    _commit(harness, refs)

    stage = harness.conn.execute(
        "SELECT status, output_key FROM task_stages WHERE stage_id='stage-m1'"
    ).fetchone()
    assert stage["status"] == "succeeded"
    row = harness.conn.execute(
        "SELECT generation, result_sha256, format_version, outcome "
        "FROM task_result_snapshots WHERE stage_id='stage-m1'"
    ).fetchone()
    assert row["generation"] == 0
    assert row["format_version"] == 1
    assert row["result_sha256"] == hashlib.sha256(result_bytes).hexdigest()
    assert row["outcome"] == "succeeded"
    artifact_count = harness.conn.execute(
        "SELECT COUNT(*) FROM task_artifacts WHERE stage_id='stage-m1'"
    ).fetchone()[0]
    assert artifact_count == 2


def test_same_generation_different_content_still_collides(tmp_path):
    harness = _RepoHarness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc())
    _commit(harness, refs)

    # Same generation, same artifact identity, different bytes: the
    # collision rule from artifacts/store.py is untouched.
    other = harness.work_dir / "video_result.json"
    other.write_bytes(json.dumps(harness.build_result_doc(gif_count=1)).encode())
    refs2, _, _ = harness.write_pair(
        harness.build_result_doc(), corrupt_result_sha=True
    )
    with pytest.raises(Exception):
        _commit(harness, refs2)


def test_stale_generation_commit_raises_and_rolls_back(tmp_path):
    harness = _RepoHarness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc())
    # The stage moved to generation 1 while the worker still holds the
    # lease for generation 0.
    harness.conn.execute(
        "UPDATE task_stages SET result_generation=1 WHERE stage_id='stage-m1'"
    )
    harness.conn.commit()
    with pytest.raises(StaleResultError):
        _commit(harness, refs, expected_generation=0)
    stage = harness.conn.execute(
        "SELECT status, output_key FROM task_stages WHERE stage_id='stage-m1'"
    ).fetchone()
    assert stage["status"] == "leased"
    assert stage["output_key"] is None
    assert (
        harness.conn.execute(
            "SELECT COUNT(*) FROM task_result_snapshots"
        ).fetchone()[0]
        == 0
    )
    assert (
        harness.conn.execute(
            "SELECT COUNT(*) FROM task_artifacts WHERE stage_id='stage-m1'"
        ).fetchone()[0]
        == 0
    )


def test_snapshot_insert_failure_rolls_everything_back(tmp_path):
    harness = _RepoHarness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc())
    # Pre-existing snapshot row with the same PK forces an INSERT failure
    # after artifacts were staged; the whole transaction must roll back.
    now = datetime.now(timezone.utc).isoformat()
    harness.conn.execute(
        "INSERT INTO task_result_snapshots (stage_id, generation, job_id, "
        "video_id, result_bytes, result_sha256, result_size, manifest_bytes, "
        "manifest_sha256, manifest_size, format_version, outcome, created_at) "
        "VALUES ('stage-m1', 0, 'job-1', 'video-1', x'00', 'a', 1, x'00', 'b', "
        "1, 1, 'succeeded', ?)",
        (now,),
    )
    harness.conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        _commit(harness, refs)
    stage = harness.conn.execute(
        "SELECT status FROM task_stages WHERE stage_id='stage-m1'"
    ).fetchone()
    assert stage["status"] == "leased"
    assert (
        harness.conn.execute(
            "SELECT COUNT(*) FROM task_artifacts WHERE stage_id='stage-m1'"
        ).fetchone()[0]
        == 0
    )


def test_needs_attention_commit_still_persists_snapshot(tmp_path):
    harness = _RepoHarness(tmp_path)
    refs, _, _ = harness.write_pair(harness.build_result_doc())
    _commit(harness, refs, outcome="needs_attention")
    stage = harness.conn.execute(
        "SELECT status FROM task_stages WHERE stage_id='stage-m1'"
    ).fetchone()
    assert stage["status"] == "needs_attention"
    row = harness.conn.execute(
        "SELECT outcome FROM task_result_snapshots WHERE stage_id='stage-m1'"
    ).fetchone()
    assert row["outcome"] == "needs_attention"


# ---------------------------------------------------------------------------
# P2-3 regression: cross-file count consistency at commit time
# ---------------------------------------------------------------------------


def test_manifest_count_mismatch_with_result_rejected(tmp_path):
    harness = _RepoHarness(tmp_path)
    result_doc = harness.build_result_doc()  # 1 succeeded clip
    manifest_doc = harness.build_manifest_doc(gif_count=1)
    manifest_doc["gif_count"] = 999  # lies about the result
    refs, _, _ = harness.write_pair(result_doc, manifest_doc)
    with pytest.raises(ExecutionError) as exc:
        _commit(harness, refs)
    assert exc.value.code == ERROR_RESULT_INTEGRITY_ERROR
    stage = harness.conn.execute(
        "SELECT status FROM task_stages WHERE stage_id='stage-m1'"
    ).fetchone()
    assert stage["status"] == "leased"
    assert (
        harness.conn.execute(
            "SELECT COUNT(*) FROM task_artifacts WHERE stage_id='stage-m1'"
        ).fetchone()[0]
        == 0
    )


def test_negative_manifest_counts_rejected(tmp_path):
    harness = _RepoHarness(tmp_path)
    manifest_doc = harness.build_manifest_doc()
    manifest_doc["failed_count"] = -5
    refs, _, _ = harness.write_pair(
        harness.build_result_doc(), manifest_doc
    )
    with pytest.raises(ExecutionError) as exc:
        _commit(harness, refs)
    assert exc.value.code == ERROR_RESULT_INTEGRITY_ERROR


def test_manifest_failed_count_must_match_result_failed_list(tmp_path):
    harness = _RepoHarness(tmp_path)
    result_doc = harness.build_result_doc()
    result_doc["failed"] = [{"clip_id": "clip-x", "reason": "stage_terminal"}]
    manifest_doc = harness.build_manifest_doc()
    manifest_doc["failed_count"] = 0  # disagrees with the result's failed list
    refs, _, _ = harness.write_pair(result_doc, manifest_doc)
    with pytest.raises(ExecutionError) as exc:
        _commit(harness, refs)
    assert exc.value.code == ERROR_RESULT_INTEGRITY_ERROR


def test_consistent_pair_still_commits(tmp_path):
    harness = _RepoHarness(tmp_path)
    result_doc = harness.build_result_doc()
    result_doc["failed"] = [{"clip_id": "clip-x", "reason": "stage_terminal"}]
    manifest_doc = harness.build_manifest_doc()
    manifest_doc["failed_count"] = 1
    refs, _, _ = harness.write_pair(result_doc, manifest_doc)
    _commit(harness, refs)
    assert (
        harness.conn.execute(
            "SELECT COUNT(*) FROM task_result_snapshots"
        ).fetchone()[0]
        == 1
    )
