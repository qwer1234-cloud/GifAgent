from __future__ import annotations

import hashlib
import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.routers import favorite_search as routes


@pytest.fixture
def library(tmp_path, monkeypatch):
    animation = tmp_path / "favorite.webp"
    Image.new("RGB", (12, 14), "green").save(animation)
    source = tmp_path / "new film.mp4"
    source.write_bytes(b"source content")
    favorite = {"favorite_id": "favorite-1", "candidate_id": "candidate-1",
                "name": animation.name, "path": str(animation), "available": True,
                "source_video_path": "old.mp4", "start_sec": 12, "end_sec": 15}

    def get_favorite(key):
        if key != favorite["favorite_id"]:
            raise ValueError("missing favorite")
        return favorite

    def list_favorites(query="", limit=50, offset=0):
        rows = [favorite] if query.lower() in favorite["name"].lower() else []
        return rows[offset:offset + limit]

    monkeypatch.setattr(routes.engine, "get_favorite", get_favorite)
    monkeypatch.setattr(routes.engine, "get_favorite_by_candidate",
                        lambda key: get_favorite("favorite-1" if key == "candidate-1" else ""))
    monkeypatch.setattr(routes.engine, "list_favorites", list_favorites)
    result = {"favorite": favorite, "video_path": str(source),
              "video_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
              "model": "visual model", "index_window_count": 6, "duration_sec": 25.0,
              "index_cache_hit": True, "index_version": "v1",
              "matches": [{"favorite_id": favorite["favorite_id"], "candidate_id": "candidate-1",
                           "start_sec": 4.5, "end_sec": 10.5, "score": .831}]}
    monkeypatch.setattr(routes.engine, "search_favorite", lambda *a, **kw: result)
    app = FastAPI()
    app.include_router(routes.router)
    with ThreadPoolExecutor(max_workers=1) as pool, TestClient(app) as http:
        monkeypatch.setattr(routes, "_jobs", {})
        monkeypatch.setattr(routes, "_executor", pool)
        yield http, favorite, source, result


def wait_for(http, job_id, *, quality=False):
    for _ in range(100):
        response = http.get(f"/api/favorite-search/jobs/{job_id}")
        response.raise_for_status()
        state = response.json()
        status = (state["quality"] if quality else state)["status"]
        if status in {"ready", "failed"}:
            return state
        time.sleep(.02)
    pytest.fail("background job did not finish")


def start(http, favorite, source):
    response = http.post("/api/favorite-search/jobs",
                         json={"favorite_id": favorite["favorite_id"], "video_path": str(source)})
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def test_page_and_favorite_selection(library):
    http, favorite, source, _ = library
    page = http.get("/favorite-search")
    assert page.status_code == 200
    assert "收藏找片段" in page.text and "质量检查" in page.text
    rows = http.get("/api/favorite-search/favorites", params={"q": "WEBP", "limit": 1}).json()
    assert rows["items"] == [favorite] and rows["has_more"] is False
    assert http.get("/api/favorite-search/favorites", params={"q": "missing"}).json()["items"] == []
    assert http.get("/api/favorite-search/favorites/by-candidate/candidate-1").json() == favorite
    assert http.get("/api/favorite-search/favorites/by-candidate/never-favorited").status_code == 404
    prefix = "/api/favorite-search/favorites/favorite-1"
    assert http.get(prefix + "/preview").headers["content-type"] == "image/webp"
    thumb = http.get(prefix + "/thumbnail")
    assert thumb.status_code == 200 and Image.open(io.BytesIO(thumb.content)).format == "JPEG"
    assert http.get("/api/favorite-search/favorites/no-such-favorite/preview").status_code == 404
    assert http.post("/api/favorite-search/jobs",
                     json={"favorite_id": favorite["favorite_id"], "video_path": str(source) + ".gone"}).status_code == 400


def test_progress_and_duplicate_submission(library, monkeypatch):
    http, favorite, source, result = library
    indexing, release = threading.Event(), threading.Event()

    def search(favorite_id, video_path, *, top_k, progress):
        progress("index", 2, 6)
        indexing.set()
        assert release.wait(4)
        return result

    monkeypatch.setattr(routes.engine, "search_favorite", search)
    try:
        job_id = start(http, favorite, source)
        assert indexing.wait(2)
        assert start(http, favorite, source) == job_id
        state = http.get(f"/api/favorite-search/jobs/{job_id}").json()
        assert state["status"] == "running"
        assert state["progress"] == {"stage": "index", "done": 2, "total": 6}
        url = f"/api/favorite-search/jobs/{job_id}/quality"
        assert http.post(url, json={"hit_ids": ["x"]}).status_code == 409
    finally:
        release.set()
    assert wait_for(http, job_id)["result"]["index_cache_hit"]


def test_quality_and_preview_use_stored_hits_and_source_identity(library, monkeypatch):
    http, favorite, source, result = library
    job_id = start(http, favorite, source)
    ready = wait_for(http, job_id)
    hit = ready["result"]["matches"][0]
    assert hit["favorite_id"] == favorite["favorite_id"]
    base = f"/api/favorite-search/jobs/{job_id}"
    url = base + "/quality"
    sent = []

    def check(path, hits, *, expected_sha256):
        sent.append((str(path), hits, expected_sha256))
        return {"enabled": True, "report_only": True, "items": [
            {**item, "decision": "KEEP_AS_IS", "reasons": [], "confidence": .8} for item in hits]}

    monkeypatch.setattr(routes, "check_favorite_search_hits", check)
    assert http.post(url, json={"hit_ids": ["fake"]}).status_code == 404
    assert http.post(url, json={"hit_ids": [hit["hit_id"]] * 2}).status_code == 422
    assert http.post(url, json={"hit_ids": []}).status_code == 422
    assert http.post(url, json={"hit_ids": list("abcdef")}).status_code == 422
    assert http.post(url, json={"hit_ids": [hit["hit_id"]], "video_path": "other.mp4"}).status_code == 422
    assert http.post(url, json={"hit_ids": [hit["hit_id"]]}).status_code == 202
    report = wait_for(http, job_id, quality=True)["quality"]["report"]
    assert report["items"][0]["decision"] == "KEEP_AS_IS"
    assert sent == [(str(source), [{"hit_id": hit["hit_id"], "start_s": 4.5, "end_s": 10.5}],
                     result["video_sha256"])]

    rendered = []
    proxy = source.with_name("proxy.mp4")
    proxy.write_bytes(b"clip preview")
    def render(path: Path, start, end):
        rendered.append((path, start, end))
        return proxy
    monkeypatch.setattr(routes, "render_context_mp4", render)
    preview = base + f"/matches/{hit['hit_id']}/preview"
    assert http.get(preview).content == b"clip preview"
    assert rendered == [(source, 4.5, 10.5)]
    source.write_bytes(b"another recording")
    assert http.get(preview).status_code == 409
    assert http.post(url, json={"hit_ids": [hit["hit_id"]]}).status_code == 202
    assert wait_for(http, job_id, quality=True)["quality"]["status"] == "failed"
    assert len(sent) == 1


def test_search_failure_is_reported_to_polling_client(library, monkeypatch):
    http, favorite, source, _ = library
    def unavailable(*args, **kwargs):
        raise RuntimeError("embedding worker unavailable")
    monkeypatch.setattr(routes.engine, "search_favorite", unavailable)
    job = wait_for(http, start(http, favorite, source))
    assert job["status"] == "failed" and "embedding worker unavailable" in job["error"]


def test_desktop_local_picker_and_cancel(library, monkeypatch):
    import webview
    from types import SimpleNamespace

    http, _, source, _ = library
    url = "/api/local-video/pick"
    monkeypatch.setattr(webview, "windows", [])
    assert http.post(url, json={}).status_code == 409
    selections = iter([(str(source),), None])
    window = SimpleNamespace(create_file_dialog=lambda *_args, **_kwargs: next(selections))
    monkeypatch.setattr(webview, "windows", [window])
    assert http.post(url, json={}).json() == {"path": str(source)}
    assert http.post(url, json={}).json() == {"path": None}
