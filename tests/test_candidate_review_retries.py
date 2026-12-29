"""Lost-response retries on the real candidate routes, with isolated WAL connections."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import candidates as api
from app.services import preference_events as events
from app.services.preference_schema import apply_preference_schema


RATE = "/api/candidates/A/feedback"
UNDO = "/api/candidates/undo-last"
PAIR = "/api/candidates/pairwise"


@pytest.fixture
def review(tmp_path, monkeypatch):
    db = tmp_path / "review.db"
    connections = []
    effects = []

    def connect():
        conn = sqlite3.connect(db, check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        connections.append(conn)
        return conn

    def restart():
        while connections:
            connections.pop().close()
        conn = connect()
        conn.execute("PRAGMA journal_mode=WAL")
        apply_preference_schema(conn)
        return conn

    conn = restart()
    for cid in ("A", "B"):
        gif = tmp_path / f"{cid}.gif"
        gif.write_bytes(b"gif")
        conn.execute(
            """INSERT INTO candidate_gifs
               (candidate_id, source_run_id, source_run_candidate_id, source_video_sha256,
                source_video_path, start_sec, end_sec, artifact_path)
               VALUES (?, 'run', ?, 'video', 'video.mp4', 0, 1, ?)""",
            (cid, cid, str(gif)),
        )
    conn.commit()

    def record_effect(conn, name):
        assert not conn.in_transaction
        effects.append(name)

    monkeypatch.setattr(api, "get_connection", connect)
    monkeypatch.setattr(
        events.PreferenceEventService, "_best_effort_scoring_vector",
        lambda self, *args: record_effect(self.conn, "vector"),
    )
    monkeypatch.setattr(
        events, "_best_effort_enqueue_learning", lambda conn: record_effect(conn, "learning"),
    )
    app = FastAPI()
    app.include_router(api.router)
    try:
        with TestClient(app) as client:
            yield client, conn, restart, effects
    finally:
        for connection in connections:
            connection.close()


def test_lost_feedback_response_after_correction_and_restart(review, tmp_path):
    client, _, restart, effects = review
    gif = tmp_path / "A.gif"
    body = dict(rating="like", idempotency_key="rate", note="good", expected_artifact_path=str(gif))
    first = client.post(RATE, json=body)
    assert first.status_code == 200
    assert "Idempotency-Replayed" not in first.headers
    original = first.json()
    assert original["status"] == "liked"
    replay = client.post(RATE, json=body)
    assert replay.json() == original
    assert replay.headers["Idempotency-Replayed"] == "true"
    conn = restart()
    events.PreferenceEventService(conn).correct_feedback(original["event_id"], "dislike", "changed")
    gif.unlink()
    assert client.post(RATE, json=body).json() == original
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "disliked"
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 2
    assert effects == ["vector", "learning"] * 2


def test_lost_undo_response_does_not_undo_earlier_or_later_action(review):
    client, _, restart, effects = review
    client.post(RATE, json={"rating": "neutral"})
    vote = {"rating": "like", "idempotency_key": "vote"}
    original = client.post(RATE, json=vote).json()
    undo = {"idempotency_key": "undo"}
    first = client.post(UNDO, json=undo).json()
    assert first == dict(status="undone", event_id=original["event_id"], candidate_id="A", rating="like")
    replay = client.post(UNDO, json=undo)
    assert replay.json() == first
    assert replay.headers["Idempotency-Replayed"] == "true"
    conn = restart()
    client.post(RATE, json={"rating": "dislike"})
    assert client.post(RATE, json=vote).json() == original
    assert client.post(UNDO, json=undo).json() == first
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "disliked"
    assert conn.execute("SELECT COUNT(*) FROM preference_events WHERE undone_at IS NULL").fetchone()[0] == 2
    assert effects == ["vector", "learning"] * 2 + ["learning", "vector", "learning"]


def test_empty_undo_replay_after_new_pair_and_restart(review):
    client, _, restart, effects = review
    empty = {"idempotency_key": "empty"}
    first = client.post(UNDO, json=empty).json()
    assert first == dict(status="nothing_to_undo", event_id=None, candidate_id=None)
    conn = restart()
    client.post(PAIR, json={"winner_id": "A", "loser_id": "B"}).raise_for_status()
    assert client.post(UNDO, json=empty).json() == first
    assert conn.execute("SELECT COUNT(*) FROM preference_events WHERE undone_at IS NULL").fetchone()[0] == 2
    undo = {"idempotency_key": "pair-undo"}
    pair = client.post(UNDO, json=undo).json()
    assert pair["status"] == "undone"
    assert client.post(UNDO, json=undo).json() == pair
    assert conn.execute("SELECT COUNT(*) FROM preference_events WHERE undone_at IS NULL").fetchone()[0] == 0
    assert effects == ["vector", "vector", "learning", "learning"]


def test_keys_bind_payload_and_operation_and_ignore_uncommitted_requests(review, tmp_path):
    client, conn, _, effects = review
    body = {"rating": "like", "idempotency_key": "one"}
    missing = "/api/candidates/missing/feedback"
    assert client.post(missing, json=body).status_code == 404
    wrong_path = dict(body, expected_artifact_path=str(tmp_path / "B.gif"))
    assert client.post(RATE, json=wrong_path).json()["detail"]["error"] == "candidate_path_changed"
    assert client.post(RATE, json=body).status_code == 200
    for endpoint, request in (
        (missing, body), (RATE, wrong_path), (RATE, dict(body, note="new")),
        (RATE, dict(body, rating="dislike")), (UNDO, {"idempotency_key": "one"}),
    ):
        conflict = client.post(endpoint, json=request)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error"] == "idempotency_conflict"
    assert client.post(UNDO, json={"idempotency_key": "two"}).status_code == 200
    assert client.post(RATE, json=dict(body, idempotency_key="two")).status_code == 409
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 1
    assert effects == ["vector", "learning", "learning"]


def test_unkeyed_legacy_clients_and_invalid_keys(review):
    client, conn, _, _ = review
    for key in ("", "x" * 129, 7):
        assert client.post(RATE, json={"rating": "like", "idempotency_key": key}).status_code == 422
        assert client.post(UNDO, json={"idempotency_key": key}).status_code == 422
    first = client.post(RATE, json={"rating": "like"}).json()
    second = client.post(RATE, json={"rating": "like"}).json()
    assert first["event_id"] != second["event_id"]
    assert client.post(UNDO).json()["event_id"] == second["event_id"]
    assert client.post(UNDO, json={}).json()["event_id"] == first["event_id"]
    assert conn.execute("SELECT COUNT(*) FROM preference_action_receipts").fetchone()[0] == 0


@pytest.mark.parametrize("endpoint", [RATE, UNDO])
@pytest.mark.parametrize("mode", ["new", "replay", "conflict"])
def test_keyed_review_leaves_callers_transaction_untouched(review, endpoint, mode):
    client, conn, _, effects = review
    other = api.get_connection()
    service = events.PreferenceEventService(conn)
    key = "same-action"
    vote = {"rating": "like", "idempotency_key": key}
    undo = {"idempotency_key": key}
    client.post(RATE, json={"rating": "neutral"}).raise_for_status()
    if mode != "new":
        previous = endpoint if mode == "replay" else (UNDO if endpoint == RATE else RATE)
        client.post(previous, json=vote if previous == RATE else undo).raise_for_status()
    effects.clear()

    def status(db):
        return db.execute("SELECT status FROM candidate_gifs WHERE candidate_id='B'").fetchone()[0]

    # Exercise both implicit writes and an explicit caller transaction.
    if endpoint == RATE:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE candidate_gifs SET status='disliked' WHERE candidate_id='B'")
    assert conn.in_transaction and status(other) == "candidate"
    sql = []
    conn.set_trace_callback(sql.append)
    try:
        with pytest.raises(sqlite3.OperationalError, match="active transaction"):
            if endpoint == RATE:
                service.record_candidate_feedback(
                    "A", "like", note=None, expected_artifact_path=None, idempotency_key=key,
                    validate_artifact=lambda *_: pytest.fail("validation ran inside caller transaction"),
                )
            else:
                service.undo_last_candidate_action(idempotency_key=key)
    finally:
        conn.set_trace_callback(None)

    assert not sql and not effects
    assert conn.in_transaction and status(conn) == "disliked" and status(other) == "candidate"
    if endpoint == RATE:
        conn.commit()
        assert status(other) == "disliked"
    else:
        conn.rollback()
        assert status(conn) == status(other) == "candidate"

    # Once the caller finishes, the real route can still create, replay or reject the request.
    result = client.post(endpoint, json=vote if endpoint == RATE else undo)
    assert result.status_code == (409 if mode == "conflict" else 200)
    assert ("Idempotency-Replayed" in result.headers) == (mode == "replay")
    assert bool(effects) == (mode == "new")


def test_unkeyed_service_keeps_legacy_transaction_behavior(review):
    _, conn, _, effects = review
    service = events.PreferenceEventService(conn)
    conn.execute("BEGIN IMMEDIATE")
    vote = service.record_candidate_feedback(
        "A", "like", note=None, expected_artifact_path=None, validate_artifact=api._validate_feedback_artifact,
    )
    assert vote["status"] == "liked" and not conn.in_transaction
    conn.execute("BEGIN IMMEDIATE")
    undo = service.undo_last_candidate_action()
    assert undo["event_id"] == vote["event_id"] and not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM preference_action_receipts").fetchone()[0] == 0
    assert effects == ["vector", "learning", "learning"]


def test_existing_database_upgrades_without_rewriting_feedback_and_replays_skip(review):
    client, conn, restart, _ = review
    first = client.post(RATE, json={"rating": "like"}).json()
    before = dict(conn.execute("SELECT * FROM preference_events").fetchone())
    assert before["event_id"] == first["event_id"]
    # Simulate a database created before the receipt table was introduced.
    conn.execute("DROP TABLE preference_action_receipts")
    conn = restart()
    assert dict(conn.execute("SELECT * FROM preference_events").fetchone()) == before
    skip = {"rating": "skip", "idempotency_key": "skip"}
    original = client.post(RATE, json=skip).json()
    assert original["status"] == "liked"
    client.post(RATE, json={"rating": "dislike"}).raise_for_status()
    conn = restart()
    assert client.post(RATE, json=skip).json() == original
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "disliked"
    assert conn.execute("SELECT COUNT(*) FROM preference_action_receipts").fetchone()[0] == 1


@pytest.mark.parametrize("endpoint", [RATE, UNDO])
def test_receipt_write_failure_rolls_back_action_and_allows_retry(review, endpoint):
    client, conn, _, effects = review
    body = {"idempotency_key": "retry"}
    if endpoint == UNDO:
        client.post(RATE, json={"rating": "like"}).raise_for_status()
        effects.clear()
    else:
        body["rating"] = "like"
    conn.execute(
        """CREATE TRIGGER fail_receipt BEFORE INSERT ON preference_action_receipts
           BEGIN SELECT RAISE(IGNORE); END"""
    )
    with pytest.raises(sqlite3.IntegrityError, match="receipt"):
        client.post(endpoint, json=body)
    assert not effects
    status = "liked" if endpoint == UNDO else "candidate"
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == status
    assert conn.execute("SELECT COUNT(*) FROM preference_events WHERE undone_at IS NULL").fetchone()[0] == int(endpoint == UNDO)
    assert conn.execute("SELECT COUNT(*) FROM preference_action_receipts").fetchone()[0] == 0
    conn.execute("DROP TRIGGER fail_receipt")
    retry = client.post(endpoint, json=body)
    assert retry.json()["status"] == ("undone" if endpoint == UNDO else "liked")
    assert "Idempotency-Replayed" not in retry.headers


def test_replay_during_slow_post_commit_hook_never_overwrites_newer_vote(review, monkeypatch):
    client, conn, _, effects = review
    committed, release = threading.Event(), threading.Event()
    original_hook = events.PreferenceEventService._best_effort_scoring_vector

    def pause(self, target_type, candidate_id, rating):
        original_hook(self, target_type, candidate_id, rating)
        if rating == "like":
            committed.set()
            assert release.wait(timeout=10)

    monkeypatch.setattr(events.PreferenceEventService, "_best_effort_scoring_vector", pause)
    first = {"idempotency_key": "first", "rating": "like"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(client.post, RATE, json=first)
        try:
            assert committed.wait(timeout=10)
            newer = client.post(RATE, json={"idempotency_key": "next", "rating": "dislike"})
            assert newer.json()["status"] == "disliked"
            replay = client.post(RATE, json=first)
            assert replay.headers["Idempotency-Replayed"] == "true"
        finally:
            release.set()
        assert delayed.result().json() == replay.json()
    assert replay.json()["status"] == "liked"
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "disliked"
    assert effects.count("learning") == effects.count("vector") == 2


def test_undo_replay_while_first_reply_delayed_does_not_undo_concurrent_rating(review, monkeypatch):
    client, conn, _, effects = review
    original = client.post(RATE, json={"rating": "like"}).json()
    committed, release = threading.Event(), threading.Event()
    original_hook = events._best_effort_enqueue_learning

    def pause_first_undo(db):
        original_hook(db)
        if not committed.is_set():
            committed.set()
            assert release.wait(timeout=10)

    monkeypatch.setattr(events, "_best_effort_enqueue_learning", pause_first_undo)
    undo = {"idempotency_key": "slow-undo"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(client.post, UNDO, json=undo)
        try:
            assert committed.wait(timeout=10)
            client.post(RATE, json={"rating": "neutral", "idempotency_key": "newer"}).raise_for_status()
            replay = client.post(UNDO, json=undo)
            assert replay.headers["Idempotency-Replayed"] == "true"
        finally:
            release.set()
        assert delayed.result().json() == replay.json()
    assert replay.json()["event_id"] == original["event_id"]
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "neutral"
    assert effects.count("learning") == 3


def test_concurrent_same_key_divergent_key_and_undo_requests(review):
    client, conn, _, effects = review
    participants = 8

    def race(endpoint, bodies):
        barrier = threading.Barrier(participants, timeout=10)

        def post(body):
            barrier.wait()
            return client.post(endpoint, json=body)

        return list(pool.map(post, bodies))

    with ThreadPoolExecutor(max_workers=participants) as pool:
        votes = race(RATE, [{"rating": "like", "idempotency_key": f"vote-{i}"}
                            for i in range(participants)])
        assert len({r.json()["event_id"] for r in votes}) == participants
        choices = race(RATE, [{"rating": rating, "idempotency_key": "contested"}
                              for rating in ("dislike", "neutral")] * (participants // 2))
        assert [r.status_code for r in choices].count(409) == participants // 2
        accepted = [r for r in choices if r.status_code == 200]
        assert len(accepted) == participants // 2
        assert len({r.json()["event_id"] for r in accepted}) == 1
        assert sum("Idempotency-Replayed" not in r.headers for r in accepted) == 1
        undos = race(UNDO, [{"idempotency_key": "shared-undo"}] * participants)
        assert {r.json()["event_id"] for r in undos} == {accepted[0].json()["event_id"]}
        assert sum("Idempotency-Replayed" not in r.headers for r in undos) == 1
    assert effects.count("vector") == participants + 1
    assert effects.count("learning") == participants + 2
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "liked"
    assert conn.execute("SELECT COUNT(*) FROM preference_events WHERE undone_at IS NULL").fetchone()[0] == participants
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
