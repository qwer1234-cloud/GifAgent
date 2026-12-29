from __future__ import annotations

import time
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.quality_lab.lighthouse_store import (
    DEFAULT_QUERY,
    InvalidSession,
    LighthouseStore,
    VoteConflict,
)
from app.routers import lighthouse_ab


def _engine(_video: Path, _query: str, _budget: int, work_dir: Path, *, extra_budget: int = 6):
    work_dir.mkdir(parents=True, exist_ok=True)
    return (
        [
            {"start_s": 1, "end_s": 3, "score": 0.7},
            {"start_s": 8, "end_s": 9, "score": 0.2},
        ],
        [
            {"start_s": 1.5, "end_s": 3.5, "score": 0.9},
            {"start_s": 20, "end_s": 21, "score": 0.1},
        ],
        {"baseline_times": [1, 2], "extra_a_times": [3], "extra_b_times": [4], "requested_extra": extra_budget},
    )


@pytest.fixture
def api(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    video = source / "clip.mp4"
    video.write_bytes(b"synthetic video fixture")
    store = LighthouseStore(tmp_path / "private-lab", _engine)
    monkeypatch.setattr(lighthouse_ab, "_store", store)
    app = FastAPI()
    app.include_router(lighthouse_ab.router)
    with TestClient(app) as client:
        yield client, store, video
    monkeypatch.setattr(lighthouse_ab, "_store", None)


def _wait(store: LighthouseStore, session_id: str) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with store._connect() as db:
            row = db.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is not None and row["status"] != "running":
            return
        time.sleep(0.01)
    raise AssertionError("worker did not finish")


def _create(client: TestClient, video: Path) -> str:
    response = client.post(
        "/api/lighthouse-ab/sessions",
        json={"video_path": str(video), "query": "find a jump", "budget": 8},
    )
    assert response.status_code == 200
    return response.json()["id"]


def test_moviepy_only_reviews_changed_windows_in_original_pairs(api, monkeypatch):
    loop = pytest.importorskip("app.quality_lab.moviepy_loop", exc_type=ImportError)
    client, store, video = api
    a = [{"start_s": i, "end_s": i + 4, "score": 1} for i in (0, 1, 2)]
    b = [a[0], {**a[1], "end_s": 5.5}, {**a[2], "start_s": 1.75}]
    monkeypatch.setattr(loop, "generate_guarded_loops",
                        lambda path, budget, work, frozen: (a, b, {"baseline_times": list(range(budget))}))
    session = client.post("/api/lighthouse-ab/sessions",
                          json={"video_path": str(video), "protocol": "moviepy_loop_v2", "budget": 48}).json()["id"]
    _wait(store, session)
    state = store.get_session(session, "rank")
    assert state["mode"] == "action"
    assert state["progress"] == {"total": 2, "done": 0}
    assert state["sampling"]["base_count"] == 48 and state["sampling"]["unchanged"] == 1
    with store._connect() as db:
        import json
        pairs = json.loads(db.execute("SELECT pairs_json FROM sessions WHERE id=?", (session,)).fetchone()[0])
    assert list(pairs) == ["action"]
    assert [(p["A_index"], p["B_index"]) for p in pairs["action"]] == [(1, 1), (2, 2)]


@pytest.mark.parametrize(("field", "expected"), [
    ({}, DEFAULT_QUERY), ({"query": ""}, DEFAULT_QUERY),
    ({"query": "   "}, DEFAULT_QUERY), ({"query": None}, DEFAULT_QUERY),
    ({"query": "  a person waves  "}, "a person waves"),
])
def test_optional_query_reaches_engine_and_is_saved(api, field, expected, monkeypatch):
    client, store, video = api
    received = []
    def record(source, query, budget, work_dir, *, extra_budget=6):
        received.append((query, extra_budget))
        return _engine(source, query, budget, work_dir, extra_budget=extra_budget)
    monkeypatch.setattr(store, "_engine", record)
    response = client.post("/api/lighthouse-ab/sessions", json={"video_path": str(video), "budget": 2, **field})
    assert response.status_code == 200
    session = response.json()["id"]
    _wait(store, session)
    assert store.get_session(session, "action")["query"] == expected
    assert received == [(expected, 6)]


def test_current_pair_vote_retry_conflict_and_blind_urls(api):
    client, store, video = api
    session_id = _create(client, video)
    _wait(store, session_id)

    response = client.get(f"/api/lighthouse-ab/sessions/{session_id}?mode=action")
    assert response.status_code == 200
    state = response.json()
    assert state["status"] == "ready"
    assert state["protocol"] == "additive_v2"
    assert state["sampling"] == {"base_count": 2, "extra_a_count": 1, "extra_b_count": 1}
    first = state["pair"]
    assert first is not None
    assert first["left"]["url"].endswith(
        f"?mode=action&pair_id={first['id']}&side=left"
    )
    assert first["right"]["context_url"].endswith(
        f"?mode=action&pair_id={first['id']}&side=right"
    )
    assert "arm=" not in first["left"]["url"]
    assert "index=" not in first["right"]["context_url"]
    assert "score" not in str(first)

    vote = {"mode": "action", "pair_id": first["id"], "choice": "left"}
    first_vote = client.post(f"/api/lighthouse-ab/sessions/{session_id}/votes", json=vote)
    assert first_vote.status_code == 200
    assert first_vote.json()["pair"]["id"] != first["id"]

    retry = client.post(f"/api/lighthouse-ab/sessions/{session_id}/votes", json=vote)
    assert retry.status_code == 200
    assert retry.json()["pair"]["id"] == first_vote.json()["pair"]["id"]

    conflict = client.post(
        f"/api/lighthouse-ab/sessions/{session_id}/votes",
        json={**vote, "choice": "right"},
    )
    assert conflict.status_code == 409

    preview_url = first["left"]["url"]
    # Replace the private generated-preview resolution only for this route test;
    # it proves the URL carries no arm/index and the API does not return a source path.
    dummy = video.parent / "preview.mp4"
    dummy.write_bytes(b"synthetic preview")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(store, "resolve_video", lambda *_args, **_kwargs: dummy)
    preview = client.get(preview_url)
    assert preview.status_code == 200
    assert preview.headers["content-type"].startswith("video/mp4")
    assert "inline" in preview.headers.get("content-disposition", "")
    assert str(video) not in preview.text
    monkeypatch.undo()


def test_current_vote_rejects_out_of_order_and_summary_only_at_completion(api):
    client, store, video = api
    session_id = _create(client, video)
    _wait(store, session_id)
    state = client.get(f"/api/lighthouse-ab/sessions/{session_id}?mode=rank").json()
    assert "summary" not in state
    first = state["pair"]
    assert first is not None

    import json
    with store._connect() as db:
        raw = db.execute("SELECT pairs_json FROM sessions WHERE id=?", (session_id,)).fetchone()[0]
    pairs = json.loads(raw)["rank"]
    if len(pairs) > 1:
        with pytest.raises(VoteConflict):
            store.vote(session_id, "rank", pairs[1]["id"], "tie")

    current = first
    while current is not None:
        response = client.post(
            f"/api/lighthouse-ab/sessions/{session_id}/votes",
            json={"mode": "rank", "pair_id": current["id"], "choice": "tie"},
        )
        assert response.status_code == 200
        current = response.json()["pair"]
    final = client.get(f"/api/lighthouse-ab/sessions/{session_id}?mode=rank").json()
    assert final["progress"]["done"] == final["progress"]["total"]
    assert final["summary"]["tie"] == final["summary"]["total_pairs"]


def test_source_fingerprint_and_singleton_vote_validation(api):
    client, store, video = api
    session_id = _create(client, video)
    _wait(store, session_id)
    state = client.get(f"/api/lighthouse-ab/sessions/{session_id}?mode=action").json()
    assert state["pair"] is not None

    video.write_bytes(b"source changed")
    with pytest.raises(InvalidSession, match="changed"):
        store.get_session(session_id, "action")


def test_invalid_budget_rejected_without_session(api):
    client, _store, video = api
    response = client.post(
        "/api/lighthouse-ab/sessions",
        json={"video_path": str(video), "query": "query", "budget": 1},
    )
    assert response.status_code == 422
    assert client.get("/api/lighthouse-ab/sessions").json() == []


def test_votes_and_singleton_decisions_only_touch_the_private_database(api, monkeypatch):
    client, store, video = api
    connect = sqlite3.connect

    def private_connect(path, *args, **kwargs):
        assert Path(path).resolve() == store.db_path
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", private_connect)
    monkeypatch.setattr("app.quality_lab.lighthouse_store.secrets.randbits", lambda _: 1)
    session = _create(client, video)
    _wait(store, session)
    state = store.get_session(session, "action")
    state = store.vote(session, "action", state["pair"]["id"], "left")
    # The remaining unmatched A and B occurrences are independent of head-to-head wins.
    for choice in ("single_keep", "single_skip"):
        pair = state["pair"]
        assert bool(pair["left"]) != bool(pair["right"])
        with pytest.raises(InvalidSession):
            store.vote(session, "action", pair["id"], "left")
        state = store.vote(session, "action", pair["id"], choice)
    assert state["summary"]["arms"]["A"] == {"wins": 0, "single_keep": 1, "single_skip": 0}
    assert state["summary"]["arms"]["B"] == {"wins": 1, "single_keep": 0, "single_skip": 1}
    assert not list(store.root.rglob("*.gif"))
    assert not list(store.root.rglob("*.webp"))
    assert store.get_session(session, "rank")["progress"]["done"] == 0


def test_opening_another_server_preserves_an_active_generation(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def paused_engine(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return _engine(*args)

    video = tmp_path / "input.mp4"
    video.touch()
    owner = LighthouseStore(tmp_path / "lab", paused_engine)
    session = owner.create_session(str(video), "jump", 2)["id"]
    try:
        assert entered.wait(3)
        observer = LighthouseStore(owner.root)
        assert observer.get_session(session, "action")["status"] == "running"
    finally:
        release.set()
    _wait(owner, session)
    assert observer.get_session(session, "action")["status"] == "ready"


def test_installed_schema_migration_preserves_rows_and_labels_legacy_sessions(tmp_path):
    root = tmp_path / "legacy-lab"
    root.mkdir()
    db = sqlite3.connect(root / "lighthouse.sqlite3")
    db.executescript("""
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source_path TEXT NOT NULL, source_size INTEGER NOT NULL,
            source_mtime_ns INTEGER NOT NULL, video_name TEXT NOT NULL, query TEXT NOT NULL,
            budget INTEGER NOT NULL, status TEXT NOT NULL, error TEXT, windows_json TEXT,
            pairs_json TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE votes (
            session_id TEXT NOT NULL, mode TEXT NOT NULL, pair_id TEXT NOT NULL,
            choice TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(session_id, mode, pair_id)
        );
        INSERT INTO sessions(id,source_path,source_size,source_mtime_ns,video_name,query,budget,status,windows_json,pairs_json)
        VALUES('old','/missing.mp4',1,2,'old.mp4','query',4,'ready','{"A":[],"B":[]}','{"action":[]}');
        INSERT INTO votes(session_id,mode,pair_id,choice) VALUES('old','action','p1','left');
    """)
    db.close()
    store = LighthouseStore(root, _engine)
    with store._connect() as migrated:
        row = migrated.execute("SELECT protocol,extra_budget,windows_json,pairs_json FROM sessions WHERE id='old'").fetchone()
        vote_count = migrated.execute("SELECT count(*) FROM votes WHERE session_id='old'").fetchone()[0]
    assert row["protocol"] == "replacement_v1"
    assert row["extra_budget"] == 0
    assert row["windows_json"] == '{"A":[],"B":[]}'
    assert row["pairs_json"] == '{"action":[]}'
    assert vote_count == 1
    assert store.list_sessions()[0]["protocol"] == "replacement_v1"


def test_additive_extra_budget_is_validated_and_persisted(api):
    client, store, video = api
    response = client.post("/api/lighthouse-ab/sessions", json={
        "video_path": str(video), "budget": 5, "extra_budget": 9,
    })
    assert response.status_code == 200
    session_id = response.json()["id"]
    _wait(store, session_id)
    state = store.get_session(session_id, "action")
    assert state["protocol"] == "additive_v2"
    assert state["budget"] == 5
    assert state["extra_budget"] == 9
    assert state["sampling"] == {"base_count": 2, "extra_a_count": 1, "extra_b_count": 1}
    assert "baseline_times" not in state["sampling"]
    listed = client.get("/api/lighthouse-ab/sessions")
    assert listed.status_code == 200
    assert listed.json()[0]["protocol"] == "additive_v2"
    detail = client.get(f"/api/lighthouse-ab/sessions/{session_id}?mode=action")
    assert detail.status_code == 200
    assert detail.json()["sampling"] == state["sampling"]
    with store._connect() as db:
        metadata = db.execute("SELECT sampling_json FROM sessions WHERE id=?", (session_id,)).fetchone()[0]
    assert '"requested_extra": 9' in metadata
    invalid = client.post("/api/lighthouse-ab/sessions", json={
        "video_path": str(video), "budget": 5, "extra_budget": 0,
    })
    assert invalid.status_code == 422
