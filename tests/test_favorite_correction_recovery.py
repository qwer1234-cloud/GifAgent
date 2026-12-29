"""Cross-connection correction and undo regressions, using only the isolated review fixture."""
import sqlite3

import pytest

from app.services.favorites import FavoriteConflict, FavoriteService
from app.services.preference_events import PreferenceEventService, load_latest_scoring_events
from tests.test_candidate_review_retries import RATE, UNDO, review as review


FAVORITE = "/api/candidates/A/favorite"


def _correct(client, event_id, rating):
    return client.post(
        f"/api/candidates/events/{event_id}/correct",
        json={"replacement_rating": rating, "reason": "changed"},
    )


def _current(conn):
    return load_latest_scoring_events(conn).get("candidate_gif:A")


def _favorite_id(conn):
    row = conn.execute("SELECT favorite_id FROM favorite_gifs WHERE candidate_id='A'").fetchone()
    return row[0] if row else None


@pytest.mark.parametrize("replacement", ["favorite", "like", "neutral"])
def test_delayed_correction_cannot_reactivate_undone_event(review, replacement):
    client, conn, _, effects = review
    body = {"rating": "dislike", "idempotency_key": "old"}
    vote = client.post(RATE, json=body).json()
    assert client.post(UNDO, json={"idempotency_key": "undo"}).json()["event_id"] == vote["event_id"]
    effects.clear()
    response = _correct(client, vote["event_id"], replacement)
    assert response.status_code == 409 and response.json()["detail"]["error"] == "event_undone"
    assert client.post(RATE, json=body).json() == vote
    assert _current(conn) is _favorite_id(conn) is None
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id='A'").fetchone()[0] == "candidate"
    assert not effects


@pytest.mark.parametrize("release_first", ["original", "correction"])
def test_favorite_row_survives_until_both_independent_claims_end(review, release_first):
    client, conn, restart, _ = review
    client.post(FAVORITE, json={"idempotency_key": "first"}).raise_for_status()
    original = _current(conn)["event_id"]
    favorite_id = _favorite_id(conn)
    vote = client.post(RATE, json={"rating": "dislike"}).json()
    second = _correct(client, vote["event_id"], "favorite").json()["event_id"]
    conn = restart()
    assert _favorite_id(conn) == favorite_id

    def undo():
        body = {"idempotency_key": "undo-first"}
        result = client.post(UNDO, json=body).json()
        assert result["event_id"] == original
        assert client.post(UNDO, json=body).json() == result

    if release_first == "original":
        undo()
        assert _current(conn)["event_id"] == second
        assert _favorite_id(conn) == favorite_id
        _correct(client, second, "neutral").raise_for_status()
    else:
        _correct(client, second, "neutral").raise_for_status()
        assert _favorite_id(conn) == favorite_id
        undo()
    assert _favorite_id(conn) is None
    assert client.post(UNDO).json()["status"] == "nothing_to_undo"


def test_correction_sharing_a_legacy_favorite_cannot_remove_it(review, tmp_path):
    client, conn, _, _ = review
    conn.execute("INSERT INTO favorite_gifs(favorite_id,candidate_id,full_path) VALUES ('old','A',?)",
                 (str(tmp_path / "A.gif"),))
    conn.commit()
    vote = client.post(RATE, json={"rating": "like", "note": "favorite"}).json()
    second = _correct(client, vote["event_id"], "favorite").json()["event_id"]
    _correct(client, second, "dislike").raise_for_status()
    assert _favorite_id(conn) == "old"


@pytest.mark.parametrize("case", ["missing", "directory", "deleted-candidate"])
def test_invalid_artifact_refuses_favorite_correction_atomically(review, tmp_path, case):
    client, conn, _, effects = review
    vote = client.post(RATE, json={"rating": "dislike"}).json()
    effects.clear()
    path = tmp_path / "A.gif"
    if case == "deleted-candidate":
        conn.execute("DELETE FROM candidate_gifs WHERE candidate_id='A'")
        conn.commit()
    else:
        path.rename(tmp_path / "moved.gif")
        if case == "directory":
            path.mkdir()
        assert client.post(FAVORITE, json={"idempotency_key": "new"}).status_code == 409
    assert _correct(client, vote["event_id"], "favorite").status_code == 409
    assert _current(conn)["event_id"] == vote["event_id"] and _favorite_id(conn) is None
    assert not effects
    if case != "deleted-candidate":
        if case == "directory":
            path.rmdir()
        (tmp_path / "moved.gif").rename(path)
        _correct(client, vote["event_id"], "favorite").raise_for_status()
        assert _favorite_id(conn) and effects == ["vector", "learning"]


def test_ignored_status_update_rolls_back_the_entire_correction(review):
    client, conn, _, effects = review
    client.post(FAVORITE, json={}).raise_for_status()
    original = _current(conn)["event_id"]
    favorite_id = _favorite_id(conn)
    effects.clear()
    conn.execute("CREATE TRIGGER block BEFORE UPDATE OF status ON candidate_gifs BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(sqlite3.IntegrityError, match="status"):
        _correct(client, original, "dislike")
    assert _current(conn)["event_id"] == original and _favorite_id(conn) == favorite_id
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 1
    assert not effects


@pytest.mark.parametrize("directory", [False, True])
def test_registered_candidate_cannot_claim_an_unavailable_file_directly(review, tmp_path, directory):
    _, conn, _, effects = review
    path = tmp_path / "A.gif"
    path.rename(tmp_path / "moved.gif")
    if directory:
        path.mkdir()
    with pytest.raises(FavoriteConflict):
        FavoriteService(conn).favorite("A", str(path))
    assert _current(conn) is _favorite_id(conn) is None
    assert not effects and not conn.in_transaction


@pytest.mark.parametrize("operation", ["favorite", "correction", "pairwise", "undo"])
def test_explicit_sqlite_autocommit_is_rejected_before_begin(review, tmp_path, operation):
    if not hasattr(sqlite3.Connection, "autocommit"):
        pytest.skip("explicit autocommit requires Python 3.12+")
    client, conn, _, effects = review
    vote = client.post(RATE, json={"rating": "dislike"}).json()
    effects.clear()
    conn.autocommit = True
    service = PreferenceEventService(conn)
    with pytest.raises(sqlite3.OperationalError, match="autocommit"):
        if operation == "favorite":
            FavoriteService(conn).favorite("A", str(tmp_path / "A.gif"))
        elif operation == "correction":
            service.correct_feedback(vote["event_id"], "favorite", "changed")
        elif operation == "pairwise":
            service.record_pairwise("A", "B", idempotency_key="pair")
        else:
            service.undo_last_candidate_action(idempotency_key="undo")
    assert not conn.in_transaction and not effects
    assert _current(conn)["event_id"] == vote["event_id"] and _favorite_id(conn) is None
