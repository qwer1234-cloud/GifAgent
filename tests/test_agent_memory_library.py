"""End-to-end checks for the workbench's read-only preference projection."""
from __future__ import annotations

from contextlib import closing
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pytest

from app.routers import workbench
from app.services.agent_memory.library import load_candidates, preview, ratings
from app.services.agent_memory.motion_cache import cache_path
from app.services.preference_schema import apply_preference_schema
from scripts.verify.memory_fixture import populate


@pytest.fixture
def db(tmp_path):
    with closing(sqlite3.connect(tmp_path / "library.sqlite")) as conn:
        apply_preference_schema(conn)
        populate(conn, tmp_path / "images")
        conn.commit()
        yield conn


def ranks(result):
    return [r.original_rank for r in result.suggestions]


def test_workbench_reads_without_migrations_or_an_embedder(db, monkeypatch, tmp_path):
    path = tmp_path / "library.sqlite"
    monkeypatch.setattr(workbench, "get_library_conn",
                        lambda: sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))
    monkeypatch.setattr(workbench, "compute_text_embedding", lambda *a: pytest.fail("unexpected model call"))
    app = FastAPI()
    app.include_router(workbench.router)
    before = path.read_bytes()
    with TestClient(app) as client:
        base = "/api/workbench/candidates/memory-0-0/agent-memory"
        response = client.get(base)
        assert response.status_code == 200
        data = response.json()
        assert data["memory"]["preserved"] == 3
        assert len(data["media"]) == 5 and len(data["memory"]["suggestions"]) == 5
        assert data["memory"]["motion_cache"] == "absent"
        assert data["memory"]["history_size"] == 12
        assert data["memory"]["channel_films"] == {"text": 4, "motion": 0, "edit": 0}
        assert [s["original_rank"] for s in data["memory"]["suggestions"]] == [1, 2, 3, 5, 4]
        open_preview = client.get(base + "?preserve_top3=false").json()["memory"]
        assert [s["original_rank"] for s in open_preview["suggestions"]] == [3, 5, 2, 1, 4]
        assert client.get(base + "?preserve_top3=maybe").status_code == 422
        assert client.get(base.replace("memory-0-0", "unknown")).status_code == 404
    assert not cache_path(path).exists() and path.read_bytes() == before


def test_undo_and_source_exclusion_erase_their_influence_immediately(db):
    one = preview(db, "memory-0-2")
    assert ranks(one) == [1, 2, 3, 5, 4]
    groups = {"source-0": "common", "source-1": "common", "source-2": "common"}
    two = preview(db, "memory-0-2", groups=groups)
    assert ranks(two) == [1, 2, 3, 4, 5] and two.history_size == 6
    db.execute("UPDATE preference_events SET undone_at='2090' WHERE source_video_sha256 IN ('source-1','source-2')")
    db.execute("PRAGMA query_only=ON")
    before = db.total_changes
    three = preview(db, "memory-0-2")
    assert db.in_transaction and before == db.total_changes
    assert three.history_size == 6 and ranks(three) == [1, 2, 3, 4, 5]
    assert all(not i.channels and not i.evidence for i in three.suggestions)


def test_skip_supersession_and_changed_source_are_not_positive_events(db):
    assert ratings(db)["memory-1-2"] == "like"
    db.execute("""INSERT INTO preference_events(event_id,target_type,target_id,source_video_sha256,rating,
               created_at, event_kind,supersedes_event_id) VALUES
               ('skip','candidate_gif','memory-1-2','source-1','skip','2090','correction','event-memory-1-2'),
               ('foreign','candidate_gif','memory-2-2','another','like','2090','feedback',NULL),
               ('bad','media','memory-3-2','source-3','dislike','2090','feedback',NULL),
               ('reject','candidate_gif','memory-4-2','source-4','quality_reject','2090','feedback',NULL)""")
    result = ratings(db)
    assert 'memory-1-2' not in result and 'memory-2-2' not in result and 'memory-4-2' not in result
    assert result["memory-3-2"] == "like"
    db.execute("UPDATE preference_events SET undone_at='2091' WHERE event_id IN ('skip','reject')")
    result = ratings(db)
    assert 'memory-1-2' not in result and result['memory-4-2'] == 'like'


def test_favorite_is_not_double_counted_and_does_not_outlive_its_link(db):
    db.execute("INSERT INTO favorite_gifs(favorite_id,candidate_id,full_path) VALUES('f','memory-1-2','private')")
    assert ratings(db)["memory-1-2"] == "favorite" and len(ratings(db)) == 12
    db.execute("UPDATE preference_events SET rating='favorite' WHERE target_id='memory-1-2'")
    assert ratings(db)["memory-1-2"] == "favorite"
    db.execute("DELETE FROM favorite_gifs")
    assert "memory-1-2" not in ratings(db)
    db.execute("UPDATE preference_events SET rating='like',note='favorite' WHERE target_id='memory-1-2'")
    assert ratings(db)["memory-1-2"] == "like"


def test_no_preference_vector_substitution_or_stale_clip(db):
    db.execute("UPDATE candidate_vectors SET vector_type='preference' WHERE candidate_id='memory-0-0'")
    db.execute("UPDATE candidate_vectors SET text_schema_version=999 WHERE candidate_id='memory-0-1'")
    db.execute("UPDATE candidate_vectors SET vector_blob=? WHERE candidate_id='memory-0-2'",
               (np.full(768, np.nan, dtype=np.float32).tobytes(),))
    db.execute("UPDATE candidate_vectors SET embedding_model='old' WHERE candidate_id='memory-0-3'")
    db.execute("UPDATE candidate_vectors SET vector_blob=x'00' WHERE candidate_id='memory-0-4'")
    db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)
    result = preview(db, "memory-0-0")
    assert ranks(result) == [1, 2, 3, 4, 5]
    assert all(not s.channels for s in result.suggestions)


def test_different_video_in_same_import_folder_is_not_recommended(db):
    db.execute("UPDATE candidate_gifs SET source_video_path='other.mp4' WHERE candidate_id='memory-0-4'")
    db.execute("UPDATE candidate_gifs SET status='liked' WHERE candidate_id='memory-0-2'")
    db.execute("UPDATE candidate_gifs SET final_score=NULL WHERE candidate_id='memory-0-0'")
    one = preview(db, "memory-0-0")
    assert [s.candidate_id for s in one.suggestions] == ["memory-0-1", "memory-0-3", "memory-0-0"]
    assert one.suggestions[-1].delta == 0 and one.suggestions[-1].score is None
    db.execute("UPDATE candidate_gifs SET status='liked'")
    assert not preview(db, "memory-0-0").suggestions


def test_corrupted_optional_cache_does_not_break_text_or_get_rewritten(db, tmp_path):
    path = cache_path(tmp_path / "library.sqlite")
    path.write_bytes(b"unexpected archive")
    x, state = load_candidates(db, ["memory-1-1"])
    assert state == "unavailable" and x["memory-1-1"].clip is not None
    assert path.read_bytes() == b"unexpected archive"


def test_recent_history_and_candidate_caps_are_explicit(db, monkeypatch):
    from app.services.agent_memory import library
    monkeypatch.setattr(library, "MAX_HISTORY", 7)
    monkeypatch.setattr(library, "MAX_TARGETS", 4)
    result = preview(db, "memory-0-3")
    assert result.truncated and result.history_limited
    assert len(result.suggestions) == 4 and result.history_size == 7
    with pytest.raises(LookupError):
        preview(db, "memory-0-0", allowed=frozenset())
