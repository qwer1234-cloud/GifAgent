"""Offline HTTP checks for the active review queue and its ranking explanation."""
import json
import sqlite3
import warnings
from contextlib import closing

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import candidates as api
from app.services import embedding
from app.services.preference_memory import REQUIRED_EMBEDDING_DIM as DIM, REQUIRED_EMBEDDING_MODEL as MODEL
from app.services.preference_schema import apply_preference_schema


QUEUE = "/api/candidates/review-queue"


@pytest.fixture
def review(monkeypatch):
    def no_embedding(*args, **kwargs):
        pytest.fail("review reads must not embed")

    monkeypatch.setattr(embedding, "compute_text_embedding", no_embedding)
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.row_factory = sqlite3.Row
        apply_preference_schema(db)
        monkeypatch.setattr(api, "get_connection", lambda: db)
        app = FastAPI()
        app.include_router(api.router)
        with TestClient(app) as client:
            yield db, client


def _blob(dim=DIM, value=1):
    vector = np.zeros(dim, dtype=np.float32)
    vector[0] = value
    return vector.tobytes()


def _clip(db, cid, *, model=MODEL, dim=DIM, value=1, blob=None, role="clip"):
    db.execute(
        """INSERT INTO candidate_vectors
           (candidate_id, vector_type, embedding_model, embedding_dim, vector_blob)
           VALUES (?,?,?,?,?)""",
        (cid, role, model, dim, _blob(dim, value) if blob is None else blob),
    )


def _candidate(db, cid, base=0.5, **vector):
    db.execute(
        """INSERT INTO candidate_gifs
           (candidate_id,source_run_id,source_run_candidate_id,source_video_sha256,
            source_video_path,start_sec,end_sec,base_rag_similarity)
           VALUES (?,'run',?,'source','fake',0,2,?)""",
        (cid, cid, base),
    )
    _clip(db, cid, **vector)


def _profile(db, model=MODEL, dim=DIM):
    db.execute(
        """INSERT INTO preference_profile_builds
           (profile_version,event_watermark,embedding_model,embedding_dim,
            effective_feedback_count,source_video_count,config_json,status)
           VALUES ('v','2026-01-02',?,?,40,3,?,'completed')""",
        (model, dim, json.dumps({"exclude_source_videos": ["excluded"]})),
    )
    db.execute(
        """INSERT INTO preference_profiles
           (profile_id,profile_version,scope,like_count,dislike_count,neutral_count,
            confidence,liked_centroid_blob)
           VALUES ('p','v','global',30,10,0,1,?)""",
        (_blob(dim),),
    )
    db.execute("INSERT INTO preference_profile_current(slot,profile_version) VALUES('current','v')")


def _queue(client, limit=24):
    reply = client.get(QUEUE, params={"limit": limit, "seed": 42})
    assert reply.status_code == 200
    result = reply.json()
    assert result["total"] == len(result["queue"])
    return result["queue"]


def _explain(client, cid):
    return client.get(f"/api/candidates/{cid}/explanation")


def test_pending_queue_excludes_favorites_until_undo(review, monkeypatch, tmp_path):
    from app.services import preference_events as events

    db, client = review
    _candidate(db, "saved")
    _candidate(db, "open")
    file = tmp_path / "saved.gif"
    file.write_bytes(b"gif")
    db.execute("UPDATE candidate_gifs SET artifact_path=? WHERE candidate_id='saved'", (str(file),))
    db.commit()
    monkeypatch.setattr(events.PreferenceEventService, "_best_effort_scoring_vector", lambda *a: None)
    monkeypatch.setattr(events, "_best_effort_enqueue_learning", lambda *_: None)
    assert client.post("/api/candidates/saved/favorite", json={}).status_code == 200
    assert db.execute("SELECT status FROM candidate_gifs WHERE candidate_id='saved'").fetchone()[0] == "candidate"
    assert [row["candidate_id"] for row in _queue(client)] == ["open"]
    assert _explain(client, "saved").status_code == 200
    assert client.post("/api/candidates/undo-last", json={}).json()["status"] == "undone"
    assert {row["candidate_id"] for row in _queue(client)} == {"open", "saved"}


@pytest.mark.parametrize("invalid", ['"NaN"', '1e500', 'true', '-20', '9' * 400, '[' * 1200 + ']' * 1200],
                         ids=["nan", "overflow", "bool", "range", "integer", "too-deep"])
def test_malformed_tag_prior_cannot_raise_review_scores_or_break_queue(review, invalid):
    db, client = review
    _profile(db)
    _candidate(db, "A", 0.2)
    db.execute("""UPDATE candidate_gifs SET scenario_keys_json='["tag:bad"]'""")
    normal = _explain(client, "A").json()
    queue = _queue(client)
    db.execute("UPDATE preference_profiles SET tag_weights_json=?", ('{"bad":' + invalid + '}',))
    assert _explain(client, "A").json() == normal
    assert _queue(client) == queue
    db.execute("""UPDATE preference_profiles SET tag_weights_json='{"bad":0.5}'""")
    assert _explain(client, "A").json()["final_score"] == pytest.approx(normal["final_score"] + 0.025)


def test_profile_model_controls_queue_and_explanation_regardless_of_sql_order(review):
    db, client = review
    _profile(db, "custom", 5)
    for cid, base in (("A", 0.8), ("B", 0.6), ("C", 0.4), ("D", 0.2)):
        _candidate(db, cid, base, model="custom", dim=5)
    queue = _queue(client)
    before = _explain(client, "A").json()
    assert queue[0]["candidate_id"] == "A"
    assert queue[0]["score"] == pytest.approx(before["final_score"])
    _clip(db, "A", model="a-old", dim=5, value=-1)
    _clip(db, "A", model="z-old", dim=5, value=-1)
    _clip(db, "A", model="custom", dim=5, value=-1, role="preference")
    assert _queue(client) == queue
    assert _explain(client, "A").json() == before
    _clip(db, "B", model="z-old", dim=384)
    _clip(db, "C", model="z-old", blob=b"bad")
    _candidate(db, "wrong-dim", model="custom", dim=3)
    _candidate(db, "wrong-model", dim=5)
    assert _queue(client) == queue
    for cid in ("wrong-dim", "wrong-model"):
        assert _explain(client, cid).status_code == 404


def test_zero_base_is_not_missing_and_bad_scenarios_only_disable_scenario_score(review):
    db, client = review
    _profile(db)
    _candidate(db, "zero", 0)
    _candidate(db, "low", 0.25)
    _candidate(db, "missing", None)
    explanation = _explain(client, "zero").json()
    assert explanation["base_quality"] == 0.0
    assert _explain(client, "missing").json()["base_quality"] == 0.5
    expected = _queue(client)
    assert [row["candidate_id"] for row in expected[:2]] == ["missing", "low"]
    db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
    for malformed in ("{", "null", "{}", "[{}]", json.dumps(["x"] * 16)):
        db.execute("UPDATE candidate_gifs SET scenario_keys_json=? WHERE candidate_id='zero'", (malformed,))
        assert _queue(client) == expected
        assert _explain(client, "zero").json() == explanation


@pytest.mark.parametrize("published", [False, True])
def test_bad_vectors_isolated_and_legacy_clips_still_available(review, published):
    db, client = review
    if published:
        _profile(db)
    for cid in ("A", "B", "C"):
        _candidate(db, cid)
    expected = _queue(client)
    assert len(expected) == 3
    assert _explain(client, "A").status_code == 200
    _candidate(db, "only-evidence", role="preference")
    _candidate(db, "only-other", model="wrong")
    _candidate(db, "declared-short", dim=3)
    for cid, blob in (
        ("truncated", b"bad"), ("text", "xyz"), ("short", _blob(3)),
        ("nan", _blob(value=np.nan)), ("inf", _blob(value=np.inf)), ("zero", _blob(value=0)),
    ):
        _candidate(db, cid, blob=blob)
    assert _queue(client) == expected
    for row in db.execute("SELECT candidate_id FROM candidate_gifs WHERE candidate_id NOT IN ('A','B','C')"):
        assert _explain(client, row[0]).status_code == 404


def test_finite_extreme_norms_and_neutral_no_profile_order(review):
    db, client = review
    for cid, value in (("A", 1), ("B", 2), ("C", 3e38), ("D", 1e-35)):
        _candidate(db, cid, value=value)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        queue = _queue(client)
        assert _explain(client, "C").status_code == 200
    assert [row["score"] for row in queue] == [0.5, 0.5, 0.0, 0.0]


def test_clip_fingerprint_must_still_match_when_present(review):
    from app.services.candidate_vectors import EMBEDDING_TEXT_SCHEMA_VERSION, embedding_text_hash

    db, client = review
    for cid in ("legacy", "current", "stale", "old-schema"):
        _candidate(db, cid)
    db.execute("UPDATE candidate_gifs SET tags_json='[\"current\"]'")
    db.execute(
        """UPDATE candidate_vectors SET text_schema_version=?, source_text_hash=?
           WHERE candidate_id!='legacy'""",
        (EMBEDDING_TEXT_SCHEMA_VERSION, embedding_text_hash("current")),
    )
    db.execute("UPDATE candidate_vectors SET text_schema_version=1 WHERE candidate_id='old-schema'")
    db.execute("UPDATE candidate_gifs SET tags_json='[\"changed\"]' WHERE candidate_id='stale'")
    before = db.total_changes
    assert {row["candidate_id"] for row in _queue(client)} == {"legacy", "current"}
    assert _explain(client, "current").status_code == 200
    assert _explain(client, "stale").status_code == 404
    assert db.total_changes == before


@pytest.mark.parametrize("blob", [b"bad", _blob(3), _blob(value=np.nan)], ids=["bad", "short", "nan"])
def test_invalid_published_centroid_keeps_review_available_without_scoring(review, blob):
    db, client = review
    _profile(db, "custom", DIM)
    _candidate(db, "A", 0.9, model="custom")
    _candidate(db, "B", 0.1, model="custom")
    db.execute("UPDATE preference_profiles SET liked_centroid_blob=?", (blob,))
    assert _queue(client)[0]["score"] == 0.5
    explanation = _explain(client, "A").json()
    assert explanation["base_quality"] == explanation["final_score"] == 0.9
    assert "profile" in explanation["inactive_reasons"]
    assert explanation["preference_profile_version"] is None


def test_packed_centroids_use_the_profile_dimension(review):
    db, client = review
    _profile(db, "custom", 5)
    _candidate(db, "A", model="custom", dim=5)
    db.execute("UPDATE preference_profiles SET liked_centroid_blob=?", (_blob(5, -1) + _blob(5),))
    explanation = _explain(client, "A").json()
    assert explanation["preference_profile_version"] == "v"
    assert explanation["positive_similarity"] == 1.0


def test_queue_can_exceed_sqlite_parameter_limit_without_embedding_missing_clips(review):
    db, client = review
    _candidate(db, "valid")
    db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32766)
    db.executemany(
        """INSERT INTO candidate_gifs(candidate_id,source_run_id,source_run_candidate_id,
           source_video_sha256,source_video_path,start_sec,end_sec)
           VALUES (?,'run',?,'src','fake',0,1)""",
        ((str(i), str(i)) for i in range(32766)),
    )
    assert [r["candidate_id"] for r in _queue(client, 1)] == ["valid"]


def test_nearest_examples_follow_profile_cutoff_effective_feedback_and_exclusions(review):
    db, client = review
    _profile(db)
    _candidate(db, "query")
    for cid in ("corrected", "neutral", "excluded", "undone", "future", "valid", "bad"):
        _candidate(db, cid, blob=b"bad" if cid == "bad" else None)
        db.execute(
            """INSERT INTO preference_events
               (event_id,target_type,target_id,rating,source_video_sha256,created_at,undone_at)
               VALUES (?,'candidate_gif',?,'like',?,?,?)""",
            (cid, cid, cid, "2026-01-03" if cid == "future" else "2026-01-01",
             "2026-01-02" if cid == "undone" else None),
        )
    db.execute(
        """INSERT INTO preference_events
           (event_id,target_type,target_id,rating,source_video_sha256,created_at,event_kind,supersedes_event_id)
           VALUES ('c','candidate_gif','corrected','dislike','src','2026-01-02','correction','corrected'),
                  ('n','candidate_gif','neutral','neutral','src','2026-01-02','feedback',NULL),
                  ('v','candidate_gif','valid','neutral','src','2026-01-03','feedback',NULL)"""
    )
    _clip(db, "valid", model="other")
    assert _explain(client, "query").json()["nearest_positive_ids"] == ["valid"]


def test_nearest_examples_do_not_expand_all_feedback_as_sql_parameters(review):
    db, client = review
    _profile(db)
    _candidate(db, "query")
    for i in range(20):
        cid = f"liked-{i:02d}"
        _candidate(db, cid)
        db.execute(
            """INSERT INTO preference_events
               (event_id,target_type,target_id,rating,source_video_sha256,created_at)
               VALUES (?,'candidate_gif',?,'favorite','source','2026-01-02')""",
            (cid, cid),
        )
    db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
    expected = [f"liked-{i:02d}" for i in range(5)]
    assert _explain(client, "query").json()["nearest_positive_ids"] == expected
