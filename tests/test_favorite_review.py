"""Favorite review transactions against the same temporary WAL as rating retries."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import threading

import pytest

from app.services.favorites import FavoriteService
from app.services.preference_events import PreferenceEventService, load_latest_scoring_events
from tests.test_candidate_review_retries import RATE, UNDO, review as review


FAVORITE = "/api/candidates/A/favorite"
OTHER = "/api/candidates/B/favorite"


def _favorites(conn):
    return [tuple(r) for r in conn.execute("SELECT candidate_id, full_path FROM favorite_gifs")]


def _event(conn):
    return load_latest_scoring_events(conn).get("candidate_gif:A")


def test_one_favorite_one_undo_restores_original_score_and_status(review, tmp_path):
    client, conn, _, effects = review
    previous = client.post(RATE, json={"rating": "dislike"}).json()
    conn.execute("UPDATE candidate_gifs SET scenario_keys_json=? WHERE candidate_id='A'", ('["day"]',))
    conn.commit()
    effects.clear()
    body = {"expected_artifact_path": str(tmp_path / "A.gif")}
    original = client.post(FAVORITE, json=body)
    assert original.json() == dict(status="favorited", candidate_id="A", full_path=body["expected_artifact_path"])
    assert client.post(FAVORITE, json=body).json() == original.json()
    assert _event(conn)["rating"] == "like"
    assert json.loads(_event(conn)["scenario_keys_json"]) == ["day"]
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "disliked"
    undo = client.post(UNDO).json()
    assert undo["rating"] == "like"
    assert not _favorites(conn)
    assert _event(conn)["event_id"] == previous["event_id"]
    assert effects == ["vector", "learning", "learning"]


def test_manual_note_does_not_identify_a_favorite(review, tmp_path):
    client, conn, _, _ = review
    client.post(FAVORITE, json={}).raise_for_status()
    original = _event(conn)["event_id"]
    like = client.post(RATE, json={"rating": "like", "note": "favorite"}).json()
    assert client.post(UNDO).json()["event_id"] == like["event_id"]
    assert _favorites(conn) == [("A", str(tmp_path / "A.gif"))]
    assert client.post(UNDO).json()["event_id"] == original
    assert not _favorites(conn) and _event(conn) is None


def test_old_unlinked_events_and_favorite_are_not_paired_by_note_or_rating(review, tmp_path):
    client, conn, restart, _ = review
    svc = PreferenceEventService(conn)
    path = str(tmp_path / "A.gif")
    conn.execute("INSERT INTO favorite_gifs (favorite_id,candidate_id,full_path) VALUES ('old','A',?)", (path,))
    for rating in ("favorite", "like"):
        svc.record_feedback(
            target_type="candidate_gif", target_id="A", rating=rating, source_video_sha256="video",
            scenario_keys=[], note="favorite" if rating == "like" else None, update_candidate_status=False,
        )
    conn = restart()
    assert client.post(FAVORITE, json={}).status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 2
    for rating in ("like", "favorite"):
        assert client.post(UNDO).json()["rating"] == rating
        assert _favorites(conn) == [("A", path)]


def test_direct_service_still_adds_one_favorite_event_and_undo(review, tmp_path):
    _, conn, _, effects = review
    service = FavoriteService(conn)
    path = str(tmp_path / "A.gif")
    assert service.favorite("A", path)["created"] is True
    assert service.favorite("A", path)["created"] is False
    assert _event(conn)["rating"] == "favorite"
    assert effects == ["vector", "learning"]
    PreferenceEventService(conn).undo_last_candidate_action()
    assert not _favorites(conn) and _event(conn) is None


def test_replay_after_undo_and_reopen_does_not_recreate_favorite(review, tmp_path):
    client, _, restart, effects = review
    path = tmp_path / "A.gif"
    body = {"idempotency_key": "fav-one", "expected_artifact_path": str(path)}
    first = client.post(FAVORITE, json=body)
    assert first.status_code == 200 and "Idempotency-Replayed" not in first.headers
    client.post(UNDO, json={"idempotency_key": "undo"}).raise_for_status()
    path.unlink()
    conn = restart()
    replay = client.post(FAVORITE, json=body)
    assert replay.json() == first.json() and replay.headers["Idempotency-Replayed"] == "true"
    assert _event(conn) is None and not _favorites(conn)
    assert effects == ["vector", "learning", "learning"]
    for route, request in [(OTHER, body), (FAVORITE, {"idempotency_key": "fav-one"}),
                           (RATE, {**body, "rating": "like"}), (UNDO, {"idempotency_key": "fav-one"})]:
        assert client.post(route, json=request).status_code == 409
    assert client.post(FAVORITE, json={"idempotency_key": "new"}).status_code == 409


@pytest.mark.parametrize("case", ["another-owner", "stale-file"])
def test_path_conflicts_do_not_claim_success(review, tmp_path, case):
    client, conn, _, _ = review
    client.post(FAVORITE, json={}).raise_for_status()
    old = str(tmp_path / "A.gif")
    if case == "another-owner":
        path, target, endpoint = old, "B", OTHER
    else:
        path, target, endpoint = str(tmp_path / "B.gif"), "A", FAVORITE
    conn.execute("UPDATE candidate_gifs SET artifact_path=? WHERE candidate_id=?", (path, target))
    conn.commit()
    response = client.post(endpoint, json={"expected_artifact_path": path, "idempotency_key": "second"})
    assert response.status_code == 409
    assert _favorites(conn) == [("A", old)]
    assert not conn.execute("SELECT 1 FROM preference_action_receipts").fetchall()


@pytest.mark.parametrize("table", ["favorite_gifs", "preference_events", "preference_action_receipts"])
def test_suppressed_insert_leaves_no_partial_state(review, table):
    client, conn, restart, effects = review
    conn.execute(f"CREATE TRIGGER fail BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(sqlite3.IntegrityError):
        client.post(FAVORITE, json={"idempotency_key": "same"})
    conn = restart()
    assert not _favorites(conn) and _event(conn) is None and not effects
    assert not conn.execute("SELECT 1 FROM preference_action_receipts").fetchall()
    conn.execute("DROP TRIGGER fail")
    assert client.post(FAVORITE, json={"idempotency_key": "same"}).status_code == 200
    assert effects == ["vector", "learning"]


def test_failed_favorite_delete_rolls_back_undo(review):
    client, conn, _, _ = review
    client.post(FAVORITE, json={}).raise_for_status()
    conn.execute("CREATE TRIGGER fail BEFORE DELETE ON favorite_gifs BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(sqlite3.IntegrityError):
        client.post(UNDO, json={"idempotency_key": "undo"})
    assert _favorites(conn) and _event(conn)["rating"] == "like"
    conn.execute("DROP TRIGGER fail")
    assert client.post(UNDO, json={"idempotency_key": "undo"}).json()["status"] == "undone"
    assert not _favorites(conn) and _event(conn) is None


def test_correcting_favorite_does_not_resurrect_it_on_replay(review):
    client, conn, _, _ = review
    body = {"idempotency_key": "save"}
    first = client.post(FAVORITE, json=body)
    PreferenceEventService(conn).correct_feedback(_event(conn)["event_id"], "dislike", "changed")
    assert _event(conn)["rating"] == "dislike" and not _favorites(conn)
    replay = client.post(FAVORITE, json=body)
    assert replay.json() == first.json() and replay.headers["Idempotency-Replayed"] == "true"
    assert not _favorites(conn)


def test_suppressed_correction_keeps_original_favorite_and_rating(review):
    client, conn, _, _ = review
    client.post(FAVORITE, json={}).raise_for_status()
    original = _event(conn)["event_id"]
    conn.execute("CREATE TRIGGER fail BEFORE INSERT ON preference_events BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(sqlite3.IntegrityError):
        PreferenceEventService(conn).correct_feedback(original, "dislike", "changed")
    assert _favorites(conn) and _event(conn)["event_id"] == original


def test_favorite_correction_chain_preserves_identity_until_removed(review):
    client, conn, _, _ = review
    client.post(FAVORITE, json={}).raise_for_status()
    service = PreferenceEventService(conn)
    old_id = conn.execute("SELECT favorite_id FROM favorite_gifs").fetchone()[0]
    explicit = service.correct_feedback(_event(conn)["event_id"], "favorite", "stronger")
    assert conn.execute("SELECT favorite_id FROM favorite_gifs").fetchone()[0] == old_id
    service.correct_feedback(explicit.event_id, "dislike", "changed")
    assert not _favorites(conn) and _event(conn)["rating"] == "dislike"


def test_unlinked_old_event_correction_cannot_remove_another_favorite(review, tmp_path):
    client, conn, _, _ = review
    service = PreferenceEventService(conn)
    old = service.record_feedback(
        target_type="candidate_gif", target_id="A", rating="favorite", source_video_sha256="video",
        scenario_keys=[], update_candidate_status=False,
    )
    client.post(FAVORITE, json={}).raise_for_status()
    service.correct_feedback(old.event_id, "neutral", "old")
    assert _favorites(conn) == [("A", str(tmp_path / "A.gif"))]


def test_legacy_relative_path_matches_owner_and_blocks_another_candidate(review, tmp_path, monkeypatch):
    client, conn, _, _ = review
    monkeypatch.chdir(tmp_path)
    conn.execute("INSERT INTO favorite_gifs (favorite_id,candidate_id,full_path) VALUES ('old','A','./A.gif')")
    conn.execute("UPDATE candidate_gifs SET artifact_path=? WHERE candidate_id='B'", (str(tmp_path / "A.gif"),))
    conn.commit()
    assert client.post(FAVORITE, json={}).status_code == 200
    assert client.post(OTHER, json={}).status_code == 409
    assert _favorites(conn) == [("A", "./A.gif")] and _event(conn) is None


def test_correction_path_conflict_leaves_old_rating_in_place(review, tmp_path):
    client, conn, _, _ = review
    client.post(OTHER, json={}).raise_for_status()
    conn.execute("UPDATE candidate_gifs SET artifact_path=? WHERE candidate_id='A'", (str(tmp_path / "B.gif"),))
    conn.commit()
    event = client.post(RATE, json={"rating": "dislike"}).json()
    res = client.post(
        f"/api/candidates/events/{event['event_id']}/correct",
        json={"replacement_rating": "favorite", "reason": "changed"},
    )
    assert res.status_code == 409
    assert _event(conn)["event_id"] == event["event_id"]
    assert _favorites(conn) == [("B", str(tmp_path / "B.gif"))]


def test_concurrent_keyed_favorites_commit_one_action(review):
    client, conn, _, effects = review
    barrier = threading.Barrier(2)

    def request(_):
        barrier.wait(timeout=5)
        return client.post(FAVORITE, json={"idempotency_key": "same"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(request, range(2)))
    assert results[0].json() == results[1].json()
    assert sum(r.headers.get("Idempotency-Replayed") == "true" for r in results) == 1
    assert len(_favorites(conn)) == conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 1
    assert effects == ["vector", "learning"]
