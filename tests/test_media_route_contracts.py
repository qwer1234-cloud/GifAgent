"""Compatibility of the original media API, separate from candidate feedback."""
import json
import re
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import main
from app.routers import media
from app.services import embedding, indexer


@pytest.fixture
def api(monkeypatch):
    # No application lifespan: neither the library nor the vector index is opened.
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
          CREATE TABLE media (media_id TEXT PRIMARY KEY, film TEXT);
          CREATE TABLE annotations (media_id TEXT, summary TEXT);
          CREATE TABLE feedback (feedback_id TEXT PRIMARY KEY, media_id TEXT, user_rating TEXT,
                                 corrected_tags_json TEXT, favorite_reason TEXT, reviewed_at TEXT);
          CREATE TABLE frames (media_id TEXT, frame_index INTEGER, vlm_status TEXT);
          INSERT INTO media VALUES ('m', 'Movie'), ('unannotated', 'Other');
          INSERT INTO annotations VALUES ('m', 'Caption');
          INSERT INTO frames VALUES ('m', 2, 'failed'), ('m', 0, 'done'), ('m', 1, 'pending');
        """)
        monkeypatch.setattr(media, "get_connection", lambda: db)
        monkeypatch.setattr(media, "get_pending_frame_count", lambda: 1)
        fake = SimpleNamespace(count=2, search=lambda vector, top_k: [[vector, top_k]])
        monkeypatch.setattr(media, "get_index", lambda: fake)
        monkeypatch.setattr(indexer, "get_index", lambda: fake)
        monkeypatch.setattr(embedding, "compute_text_summary_embedding", lambda mid: [1])
        with closing(TestClient(main.app)) as client:
            yield client, db


def test_main_keeps_the_original_endpoint_imports():
    for route in media.router.routes:
        assert getattr(main, route.name) is route.endpoint


def test_media_review_roundtrip_and_literal_next_route(api):
    client, db = api
    assert client.get("/api/status").json() == {
        "media_count": 2, "frame_count": 3, "frames_pending": 1,
        "annotated_media": 1, "indexed_vectors": 2,
    }
    assert client.get("/api/processing-progress").json() == {"total": 3, "done": 1, "failed": 1, "pending": 1}
    details = client.get("/api/media/m").json()
    assert [f["frame_index"] for f in details["frames"]] == [0, 1, 2]
    review = client.get("/api/review/next").json()
    assert review == {"media": details["media"], "annotation": details["annotation"],
                      "feedback": None, "similar": [[[1], 5]]}
    assert client.post("/api/feedback", params={"media_id": "m"}).status_code == 422
    reply = client.post("/api/feedback", params={
        "media_id": "m", "rating": "like", "tags": " 甲, ,乙 ", "reason": "keep",
    }).json()
    assert reply["status"] == "ok" and re.fullmatch(r"fb_[0-9a-f]{12}", reply["feedback_id"])
    assert not db.in_transaction
    saved = client.get("/api/review/m").json()["feedback"]
    assert saved["feedback_id"] == reply["feedback_id"] and saved["user_rating"] == "like"
    assert json.loads(saved["corrected_tags_json"]) == ["甲", "乙"]
    assert saved["favorite_reason"] == "keep" and saved["reviewed_at"].endswith("+00:00")
    empty = client.get("/api/review/next")
    assert (empty.status_code, empty.json()) == (404, {"message": "No more items to review"})


def test_unavailable_media_and_best_effort_similarity(api, monkeypatch):
    client, _ = api
    for prefix in ("media", "review"):
        missing = client.get(f"/api/{prefix}/unknown")
        assert missing.status_code == 404 and missing.json() == {"error": "Not found"}
    assert client.get("/api/media/unannotated").json()["annotation"] is None
    monkeypatch.setattr(media, "score_media", lambda mid: None)
    error = client.get("/api/media/m/score")
    assert error.status_code == 400
    assert error.json() == {"error": "Cannot score media - no embedding available"}

    def unavailable(mid):
        raise OSError("unavailable")

    monkeypatch.setattr(embedding, "compute_text_summary_embedding", unavailable)
    assert client.get("/api/review/next").json()["similar"] == []


def test_media_operations_keep_their_request_and_response_shapes(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(media, "get", lambda key, default: "fixture")
    monkeypatch.setattr(media, "scan_and_register", lambda root: {"root": root})
    monkeypatch.setattr(media, "preprocess_all", lambda: 12)
    monkeypatch.setattr(media, "index_all_annotated", lambda: 14)
    monkeypatch.setattr(media, "score_all_unscored", lambda: {"scored": 16})
    monkeypatch.setattr(media, "score_media", lambda mid: {"id": mid, "score": 0})
    assert client.post("/api/scan").json() == {"status": "ok", "stats": {"root": "fixture"}}
    assert client.post("/api/preprocess").json() == {"status": "ok", "stats": 12}
    assert client.post("/api/build-index").json() == {"status": "ok", "stats": 14}
    assert client.post("/api/score-all").json() == {"scored": 16}
    assert client.get("/api/media/m/score").json() == {"id": "m", "score": 0}


def test_processing_guard_and_worker_finally(api, monkeypatch):
    import threading

    client, _ = api
    running = threading.Event()
    targets = []

    def thread(*, target, daemon):
        assert daemon
        return SimpleNamespace(start=lambda: targets.append(target))

    def fail():
        assert running.is_set()
        raise RuntimeError("test failure")

    monkeypatch.setattr(media, "_bg_processing", running)
    monkeypatch.setattr(media, "_scheduler", SimpleNamespace(process_pending_frames=fail))
    monkeypatch.setattr(media, "threading", SimpleNamespace(Thread=thread))
    assert client.post("/api/process-frames").json() == {"status": "started"}
    with pytest.raises(RuntimeError, match="test failure"):
        targets[0]()
    assert not running.is_set()
    running.set()
    assert client.post("/api/process-frames").json() == {
        "status": "error", "message": "Processing already in progress",
    }
    assert len(targets) == 1
