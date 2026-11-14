"""Task-level tools: v5 schema migration contract tests.

Covers the v4 -> v5 upgrade path with legacy rows, repeated reopen
idempotency, and the new v5 tables/indexes for scopes, submission
requests, and result snapshots.  All databases are temporary.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_v4_database(path: Path) -> None:
    """Create a genuine v4-shaped database (pre-v5) with legacy rows."""
    conn = sqlite3.connect(str(path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    from app.task_engine.schema import _DDL

    conn.executescript(_DDL)

    # Manually apply v3 + v4 artifact migration exactly as recorded in a
    # historical v4 database (columns + final v4 unique index).
    conn.execute("ALTER TABLE task_artifacts ADD COLUMN stage_id TEXT")
    conn.execute(
        "ALTER TABLE task_artifacts ADD COLUMN artifact_kind "
        "TEXT NOT NULL DEFAULT 'generic'"
    )
    conn.execute(
        """CREATE UNIQUE INDEX uq_artifact_stage_identity
           ON task_artifacts(stage_id, artifact_kind, COALESCE(clip_id, ''), path)
           WHERE stage_id IS NOT NULL AND stage_id != ''"""
    )
    conn.execute(
        """CREATE INDEX idx_task_artifacts_lookup
           ON task_artifacts(video_id, stage_name, artifact_kind, clip_id)"""
    )
    now = _now()
    conn.execute(
        "INSERT OR IGNORE INTO task_migrations (version, applied_at) VALUES (3, ?)",
        (now,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO task_migrations (version, applied_at) VALUES (4, ?)",
        (now,),
    )

    # Legacy job/video/stage rows with a frozen business config.
    config = {"adaptive": {"max_output": 5}, "video_paths": []}
    conn.execute(
        """INSERT INTO task_jobs
           (job_id, directory, directory_key, config_json, job_limit,
            extensions, status, created_at, updated_at)
           VALUES ('legacy-job', 'C:/old/dir', 'c:/old/dir', ?, 0, '.mp4',
                   'pending', ?, ?)""",
        (json.dumps(config), now, now),
    )
    conn.execute(
        """INSERT INTO task_videos
           (video_id, job_id, path, fingerprint, status, created_at, updated_at)
           VALUES ('legacy-video', 'legacy-job', 'C:/old/dir/a.mp4', 'fp1',
                   'pending', ?, ?)""",
        (now, now),
    )
    conn.execute(
        """INSERT INTO task_stages
           (stage_id, video_id, stage_name, clip_id, input_key, status,
            attempt_count, created_at, updated_at)
           VALUES ('legacy-stage', 'legacy-video', 'discover', NULL,
                   'input:a.mp4', 'succeeded', 1, ?, ?)""",
        (now, now),
    )
    conn.commit()
    conn.close()


def test_v4_upgrade_and_reopen_preserves_rows(tmp_path: Path) -> None:
    from app.task_engine.schema import connect_task_db

    db_path = tmp_path / "task.db"
    _build_v4_database(db_path)

    conn = connect_task_db(db_path)

    old_job = conn.execute(
        "SELECT * FROM task_jobs WHERE job_id='legacy-job'"
    ).fetchone()
    assert old_job is not None
    assert old_job["initialization_state"] == "legacy"
    assert old_job["last_error_json"] is None
    assert json.loads(old_job["config_json"])["adaptive"]["max_output"] == 5

    old_stage = conn.execute(
        "SELECT * FROM task_stages WHERE stage_id='legacy-stage'"
    ).fetchone()
    assert old_stage is not None
    assert old_stage["result_generation"] == 0

    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    versions = {
        r["version"] for r in conn.execute("SELECT version FROM task_migrations")
    }
    assert {3, 4, 5} <= versions
    conn.close()

    # Three reopens: migration must not repeat and rows must survive.
    for _ in range(3):
        conn = connect_task_db(db_path)
        counts = conn.execute(
            "SELECT version, COUNT(*) AS c FROM task_migrations GROUP BY version"
        ).fetchall()
        assert all(r["c"] == 1 for r in counts)
        stored_config = json.loads(
            conn.execute(
                "SELECT config_json FROM task_jobs WHERE job_id='legacy-job'"
            ).fetchone()["config_json"]
        )
        assert stored_config["adaptive"]["max_output"] == 5
        assert (
            conn.execute("SELECT COUNT(*) FROM task_stages").fetchone()[0] == 1
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.close()


def test_fresh_database_creates_v5_tables_and_indexes(tmp_path: Path) -> None:
    from app.task_engine.schema import connect_task_db

    conn = connect_task_db(tmp_path / "fresh.db")

    tables = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "task_execution_scopes" in tables
    assert "task_submission_requests" in tables
    assert "task_result_snapshots" in tables

    index_names = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_task_submission_requests_scope" in index_names
    assert "idx_task_result_snapshots_job_video" in index_names

    result = conn.execute("PRAGMA integrity_check").fetchone()
    assert result[0] == "ok"
    conn.close()


def test_job_defaults_initialization_state_legacy(tmp_path: Path) -> None:
    from app.task_engine.schema import connect_task_db

    conn = connect_task_db(tmp_path / "fresh.db")
    now = _now()
    conn.execute(
        """INSERT INTO task_jobs
           (job_id, directory, directory_key, config_json, job_limit,
            extensions, status, created_at, updated_at)
           VALUES ('j1', 'C:/d', 'c:/d', '{}', 0, '', 'pending', ?, ?)""",
        (now, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT initialization_state, last_error_json FROM task_jobs WHERE job_id='j1'"
    ).fetchone()
    assert row["initialization_state"] == "legacy"
    assert row["last_error_json"] is None
    conn.close()


def test_stage_result_generation_defaults_zero_and_non_negative(
    tmp_path: Path,
) -> None:
    from app.task_engine.schema import connect_task_db

    conn = connect_task_db(tmp_path / "fresh.db")
    now = _now()
    conn.execute(
        """INSERT INTO task_jobs
           (job_id, directory, directory_key, config_json, job_limit,
            extensions, status, created_at, updated_at)
           VALUES ('j1', 'C:/d', 'c:/d', '{}', 0, '', 'pending', ?, ?)""",
        (now, now),
    )
    conn.execute(
        """INSERT INTO task_videos
           (video_id, job_id, path, fingerprint, status, created_at, updated_at)
           VALUES ('v1', 'j1', 'C:/d/a.mp4', 'fp', 'pending', ?, ?)""",
        (now, now),
    )
    conn.execute(
        """INSERT INTO task_stages
           (stage_id, video_id, stage_name, clip_id, input_key, status,
            attempt_count, created_at, updated_at)
           VALUES ('s1', 'v1', 'materialize', NULL, 'k', 'succeeded', 1, ?, ?)""",
        (now, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT result_generation FROM task_stages WHERE stage_id='s1'"
    ).fetchone()
    assert row["result_generation"] == 0
    conn.close()


def test_submission_request_requires_existing_scope_row(tmp_path: Path) -> None:
    """The composite scope foreign key on task_submission_requests is
    enforced, so a request cannot reference an unregistered scope."""
    from app.task_engine.schema import connect_task_db

    conn = connect_task_db(tmp_path / "fresh.db")
    now = _now()
    conn.execute(
        """INSERT INTO task_jobs
           (job_id, directory, directory_key, config_json, job_limit,
            extensions, status, created_at, updated_at)
           VALUES ('j1', 'C:/d', 'c:/d', '{}', 0, '', 'pending', ?, ?)""",
        (now, now),
    )
    conn.commit()
    try:
        conn.execute(
            """INSERT INTO task_submission_requests
               (namespace, request_key, operation_id, request_digest,
                scope_id, scope_revision, normalized_request_json,
                input_contract_version, job_id, created_at)
               VALUES ('ns', 'rk-1', 'op-1', 'dg', 'missing-scope', 1, '{}',
                       1, 'j1', ?)""",
            (now,),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
    else:
        raise AssertionError("submission request must not reference a missing scope")
    conn.close()
