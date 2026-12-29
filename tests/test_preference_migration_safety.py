"""Transaction boundaries for preference upgrades on synthetic legacy libraries."""
from contextlib import closing
import sqlite3

import pytest

from app import db
from app.services.preference_schema import apply_preference_schema
from tests.test_preference_event_migration import _legacy_db


def _library(tmp_path, monkeypatch, *, orphans=False, null_candidate=False):
    path = tmp_path / "private-library.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    with closing(_legacy_db()) as old, closing(sqlite3.connect(path)) as conn:
        old.backup(conn)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        if orphans:
            conn.executemany(
                """INSERT INTO preference_events
                   (event_id,target_type,target_id,rating,source_video_sha256,note,undone_at)
                   VALUES (?,'candidate_gif','private-missing-target','like','private-source',
                           'private-caption',?)""",
                [("private-vote", None), ("private-undone", "2026-01-01")],
            )
        if null_candidate:
            # SQLite rowid tables can accept NULL even in a TEXT PRIMARY KEY.
            conn.execute(
                """INSERT INTO candidate_gifs
                   (candidate_id,source_run_id,source_run_candidate_id,source_video_sha256,
                    source_video_path,start_sec,end_sec)
                   VALUES (NULL,'r','n','sha','private.mp4',0,1)"""
            )
        conn.commit()
    return path


def _history(conn):
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
        for table in ("candidate_gifs", "favorite_gifs", "preference_events")
    }


def _assert_released(path, original):
    with closing(sqlite3.connect(path, timeout=0)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert _history(other) == original
        assert not other.execute(
            "SELECT 1 FROM sqlite_master WHERE name IN ('preference_events_new','preference_action_receipts')"
        ).fetchone()
        assert not other.execute("PRAGMA foreign_key_check").fetchall()
        assert other.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        other.rollback()


@pytest.mark.parametrize("null_candidate", [False, True])
def test_orphans_block_upgrade_without_leaking_history_or_retaining_lock(tmp_path, monkeypatch, null_candidate):
    path = _library(tmp_path, monkeypatch, orphans=True, null_candidate=null_candidate)
    with closing(db.get_connection()) as conn:
        original = _history(conn)
        for _ in range(2):
            with pytest.raises(RuntimeError) as error:
                apply_preference_schema(conn)
            message = str(error.value)
            assert "2 条" in message and "备份" in message and "private" not in message
            assert not conn.in_transaction
            _assert_released(path, original)


def test_failed_initialization_closes_its_connection_even_when_error_is_retained(tmp_path, monkeypatch):
    path = _library(tmp_path, monkeypatch, orphans=True)
    with closing(db.get_connection()) as conn:
        original = _history(conn)
        monkeypatch.setattr(db, "get_connection", lambda: conn)
        with pytest.raises(RuntimeError) as failure:
            db.init_db(apply_preference=True)
        assert failure.value is not None
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
        _assert_released(path, original)


def test_interruption_after_drop_rolls_back_and_next_start_can_upgrade(tmp_path, monkeypatch):
    path = _library(tmp_path, monkeypatch)
    trace = []

    def stop_at_rename(action, table, column, schema, source):
        if action == sqlite3.SQLITE_ALTER_TABLE and column == "preference_events_new":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(db.get_connection()) as conn:
        original = _history(conn)
        conn.set_trace_callback(trace.append)
        conn.set_authorizer(stop_at_rename)
        with pytest.raises(sqlite3.DatabaseError):
            apply_preference_schema(conn)
        assert "DROP TABLE preference_events" in trace
        assert not conn.in_transaction
        _assert_released(path, original)
    for _ in range(2):
        db.init_db(apply_preference=True)
        with closing(db.get_connection()) as conn:
            assert "supersedes_event_id" in {r[1] for r in conn.execute("PRAGMA table_info(preference_events)")}
            for table, rows in _history(conn).items():
                expected = original[table]
                assert [r[:len(expected[0])] for r in rows] == expected


@pytest.mark.parametrize("orphans", [False, True])
def test_upgrade_does_not_commit_or_roll_back_caller_work(tmp_path, monkeypatch, orphans):
    path = _library(tmp_path, monkeypatch, orphans=orphans)
    with closing(db.get_connection()) as conn:
        original = _history(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE candidate_gifs SET status='promoted' WHERE candidate_id='cand-3'")
        if orphans:
            with pytest.raises(RuntimeError):
                apply_preference_schema(conn)
        else:
            apply_preference_schema(conn)
        assert conn.in_transaction
        assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='cand-3'").fetchone()[0] == "promoted"
        with closing(sqlite3.connect(path, timeout=0)) as other:
            assert _history(other) == original
        conn.rollback()
        _assert_released(path, original)
