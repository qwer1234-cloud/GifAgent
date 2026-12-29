"""Offline review diagnostics use only explicitly created temporary databases."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any, Iterator

import pytest

from app.services.favorites import _favorite_id
from app.services.preference_events import load_latest_scoring_events
from app.services.preference_schema import apply_preference_schema
from scripts import inspect_review_history as audit
from tests.test_preference_event_migration import _legacy_db


@contextmanager
def _fixture(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        apply_preference_schema(db)
        # Reproduce legacy orphans without applying foreign-key enforcement.
        db.execute("PRAGMA foreign_keys=OFF")
        yield db
        db.commit()


def _event(
    db: sqlite3.Connection, cid: str, eid: str, rating: str, *, note: str | None = None,
    undone: bool = False, corrects: str | None = None, source: str = "private-source",
    date: str = "2026-01-01", target: str = "candidate_gif",
) -> None:
    db.execute(
        """INSERT INTO preference_events
           (event_id,target_id,rating,target_type,source_video_sha256,created_at,
            note,undone_at,event_kind,supersedes_event_id) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (eid, cid, rating, target, source, date, note, "later" if undone else None,
         "correction" if corrects else "feedback", corrects),
    )


def _pair(db: sqlite3.Connection, cid: str, undo: str = "like") -> None:
    _event(db, cid, cid + "1", "favorite", undone=undo in ("both", "favorite"))
    _event(db, cid, cid + "2", "like", note="favorite", undone=undo in ("both", "like"))


def _files(directory: Path) -> dict[str, tuple[int, int, str]]:
    return {
        item.name: (item.stat().st_size, item.stat().st_mtime_ns, hashlib.sha256(item.read_bytes()).hexdigest())
        for item in directory.iterdir()
    }


def _checked(path: Path) -> dict[str, Any]:
    before = _files(path.parent)
    result = audit.inspect_database(path)
    assert _files(path.parent) == before
    assert "private" not in json.dumps(result)
    return result


@contextmanager
def _legacy_file(path: Path) -> Iterator[sqlite3.Connection]:
    # Reuse the actual Phase 2 migration fixture, without applying the migration.
    with closing(_legacy_db()) as original, closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.executescript("\n".join(original.iterdump()))
        yield db
        db.commit()


def test_legacy_orphans_include_undone_rows_despite_null_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "private.db"
    with _legacy_file(path) as db:
        db.execute("UPDATE candidate_gifs SET candidate_id=NULL WHERE candidate_id='cand-1'")
        db.execute("UPDATE favorite_gifs SET favorite_id=NULL")
        db.execute("UPDATE preference_events SET undone_at='later' WHERE event_id='evt-5'")
        db.execute(
            """INSERT INTO preference_events
               (event_id,target_type,target_id,rating,source_video_sha256,undone_at,note)
               VALUES (NULL,'candidate_gif','private-orphan','like','private-sha','later','private-note'),
                      ('private-media','media','private-elsewhere','dislike','private-sha',NULL,NULL)"""
        )
        # The historical NOT IN test is poisoned by a single NULL in the subquery.
        assert db.execute(
            "SELECT COUNT(*) FROM preference_events WHERE target_type='candidate_gif' "
            "AND target_id NOT IN (SELECT candidate_id FROM candidate_gifs)"
        ).fetchone()[0] == 0
    report = _checked(path)
    assert report["inspection"] == "partial"
    assert report["migration"] == {
        "layout": "legacy", "event_rows": 7, "candidate_events": 6,
        "missing_candidate_events": 3, "missing_candidates": 2, "undone_missing_candidate_events": 2,
        "null_candidate_ids": 1, "null_event_ids": 1, "null_favorite_ids": 1,
    }
    assert report["favorites"]["missing_candidate"] == 1
    assert report["latest_favorite_without_row"] is report["adjacent_hints"] is None
    assert audit.main(["--db", str(path), "--json"]) == 2
    assert json.loads(capsys.readouterr().out) == report


def test_older_layout_without_undo_metadata_does_not_infer_it(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with _legacy_file(path) as db:
        for name in ("previous_status", "undone_at", "undone_reason"):
            db.execute(f"ALTER TABLE preference_events DROP COLUMN {name}")
        db.execute("DELETE FROM candidate_gifs WHERE candidate_id='cand-2'")
    report = _checked(path)
    assert report["migration"]["missing_candidate_events"] == 1
    assert report["migration"]["undone_missing_candidate_events"] is None


@pytest.mark.parametrize("ddl", [
    "ALTER TABLE preference_events RENAME COLUMN corrected_tags_json TO other",
    "ALTER TABLE preference_events ADD COLUMN event_kind TEXT",
    "ALTER TABLE preference_events ADD COLUMN supersedes_event_id TEXT",
])
def test_incomplete_and_mixed_phase_layouts_are_rejected(tmp_path: Path, ddl: str) -> None:
    path = tmp_path / "legacy.db"
    with _legacy_file(path) as db:
        db.execute(ddl)
    assert _checked(path) == {"inspection": "blocked", "reason": "missing_columns_preference_events"}


def test_modern_history_reports_all_missing_candidate_references(tmp_path: Path) -> None:
    path = tmp_path / "history.db"
    with _fixture(path) as db:
        _event(db, "private-a", "a1", "like")
        _event(db, "private-a", "a2", "dislike", corrects="a1")
        _event(db, "private-b", "b", "neutral", undone=True)
        _event(db, "private-media", "c", "like", target="media")
    report = _checked(path)
    assert report["inspection"] == "complete"
    assert report["candidate_references"] == {
        "missing_candidate_events": 3, "missing_candidates": 2, "undone_missing_candidate_events": 1,
    }
    assert not report["favorites"]["missing_candidate"]


def test_explicitly_shared_new_favorite_does_not_look_like_an_old_pair(tmp_path: Path) -> None:
    from app.services.favorites import _shared_correction_id

    path = tmp_path / "db"
    with _fixture(path) as db:
        _pair(db, "a", "neither")
        fid = _favorite_id("a2")
        _event(db, "a", "a3", "dislike", date="2026-01-02")
        _event(db, "a", _shared_correction_id(fid, "a3"), "favorite", corrects="a3", date="2026-01-03")
        db.execute("INSERT INTO favorite_gifs VALUES (?, 'a','D:/private/a.gif','date')", (fid,))
    report = _checked(path)
    assert report["inspection"] == "complete" and "migration" not in report
    assert report["adjacent_hints"]["adjacent"] == 0
    assert report["latest_favorite_without_row"] == {"feedback": 0, "correction": 0}


def test_aggregate_path_partitions_and_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "私有 #50%.db"
    with _fixture(path) as db:
        for cid, stored, current in (
            ("a", "D:/private/A.webp", "d:\\PRIVATE\\sub\\..\\a.webp"),
            ("b", "D:/private/B.webp", "D:/private/changed.webp"),
            ("c", "D:/private/C.webp", "private/C.webp"),
            ("d", "D:/private/D.webp", None),
            ("orphan", "D:/private/E.webp", None),
        ):
            if cid != "orphan":
                db.execute(
                    """INSERT INTO candidate_gifs
                       (candidate_id,source_run_id,source_run_candidate_id,source_video_sha256,
                        source_video_path,start_sec,end_sec,artifact_path,vlm_summary_json)
                       VALUES (?,'run',?,'private-source','private.mp4',0,1,?,'private-caption')""",
                    ("private-" + cid, cid, current),
                )
            db.execute("INSERT INTO favorite_gifs VALUES (?,?,?,'date')",
                       ("private-id-" + cid, "private-" + cid, stored))
        _event(db, "private-a", "private-event", "favorite", note="private-note")
    real_connect = sqlite3.connect

    def checked(database: str, **kwargs: Any) -> sqlite3.Connection:
        assert database == path.as_uri() + "?mode=ro&immutable=1" and kwargs["uri"]
        return real_connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", checked)
    report = _checked(path)
    assert report["inspection"] == "complete"
    assert report["favorites"] == {
        "rows": 5, "missing_candidate": 1, "path_equal": 1, "path_differs": 1, "path_unknown": 2,
    }
    assert report["latest_favorite_without_row"] == {"feedback": 0, "correction": 0}
    assert audit.main(["--db", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert audit.main(["--db", str(path)]) == 0
    assert "private" not in capsys.readouterr().out.lower()


def test_missing_rows_use_latest_effective_vote_including_corrections(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    with _fixture(path) as db:
        _event(db, "A", "A1", "favorite")
        _event(db, "A", "A2", "like", undone=True)
        _event(db, "B", "B1", "favorite")
        _event(db, "B", "B2", "neutral", corrects="B1")
        _event(db, "C", "C1", "dislike")
        _event(db, "C", "C2", "favorite", corrects="C1")
        _event(db, "D", "D1", "favorite", undone=True)
        _event(db, "E", "E1", "favorite", target="media")
        _event(db, "F", "F1", "favorite")
        _event(db, "F", "F2", "skip")
        _event(db, "G", "G2", "like")
        _event(db, "G", "G1", "favorite")  # equal timestamps use event_id, not rowid
        _event(db, "H", "H2", "favorite", date="2026-01-01")
        _event(db, "H", "H1", "dislike", date="2026-01-02")
        effective = load_latest_scoring_events(db)
        assert {v["target_id"] for v in effective.values()
                if v["target_type"] == "candidate_gif" and v["rating"] == "favorite"} == {"A", "C"}
    assert _checked(path)["latest_favorite_without_row"] == {"feedback": 1, "correction": 1}


def test_historical_pattern_is_only_a_hint_and_splits_later_changes(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with _fixture(path) as db:
        _pair(db, "a")
        _pair(db, "b")
        _event(db, "b", "b3", "skip")
        _pair(db, "c")
        _event(db, "c", "c3", "dislike", corrects="c1")
        _pair(db, "d", "favorite")
        _pair(db, "e", "both")
        _pair(db, "f", "neither")
        _pair(db, "g")
        db.execute("INSERT INTO favorite_gifs VALUES (?, 'g','D:/private/g.gif','date')", (_favorite_id("g1"),))
        _event(db, "x", "x0", "like", note="favorite", undone=True)  # free text alone
        _event(db, "x", "x1", "favorite")
        _event(db, "x", "x2", "like", note="favorite", source="other")
        _event(db, "y", "y1", "favorite")
        _event(db, "media", "y2", "like", target="media")
        _event(db, "y", "y3", "like", note="favorite")
        _event(db, "z", "z1", "favorite")
        _event(db, "other", "z2", "like", note="favorite")
    assert _checked(path)["adjacent_hints"] == {
        "adjacent": 6, "one_undone": 4, "superseded": 1, "later_effective": 1,
        "latest_favorite_without_row": 1, "other": 1,
    }


@pytest.mark.parametrize("ddl,reason", [
    ("DROP TABLE favorite_gifs", "missing_table_favorite_gifs"),
    ("ALTER TABLE preference_events RENAME COLUMN undone_at TO old", "missing_columns_preference_events"),
    ("DROP TABLE preference_events; CREATE VIEW preference_events AS SELECT load_extension('private')",
     "unsafe_table_preference_events"),
    ("ALTER TABLE candidate_gifs ADD COLUMN trap TEXT AS (lower(status))", "unsafe_table_candidate_gifs"),
])
def test_missing_or_unsafe_schema_is_not_treated_as_empty(tmp_path: Path, ddl: str, reason: str) -> None:
    path = tmp_path / "db"
    with _fixture(path) as db:
        db.executescript(ddl)
    assert _checked(path) == {"inspection": "blocked", "reason": reason}


def test_missing_note_reports_unknown_hints(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with _fixture(path) as db:
        _pair(db, "a")
        db.execute("ALTER TABLE preference_events RENAME COLUMN note TO old_note")
    report = _checked(path)
    assert report["inspection"] == "partial" and report["adjacent_hints"] is None
    assert report["latest_favorite_without_row"]["feedback"] == 1
    assert audit.main(["--db", str(path)]) == 2


def test_no_default_no_creation_and_no_wal_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private.db"
    monkeypatch.setenv("GIFAGENT_LIBRARY_DB", str(path))
    with pytest.raises(SystemExit) as exc:
        audit.main([])
    assert exc.value.code == 2
    assert _checked(path)["inspection"] == "blocked"
    assert not list(tmp_path.iterdir())
    with _fixture(path) as db:
        _pair(db, "x")
        db.commit()
        assert (tmp_path / "private.db-wal").stat().st_size > 0
        assert (tmp_path / "private.db-shm").exists()
        assert _checked(path) == {"inspection": "blocked", "reason": "sidecar-wal"}


def test_reject_live_writer_in_rollback_mode(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with _fixture(path):
        pass
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        before = _files(tmp_path)
        p = subprocess.run([sys.executable, "-B", "-m", "scripts.inspect_review_history",
                            "--db", str(path), "--json"], capture_output=True, timeout=20)
        assert p.returncode == 2 and json.loads(p.stdout)["reason"] == "locked_or_unreadable"
        assert _files(tmp_path) == before
