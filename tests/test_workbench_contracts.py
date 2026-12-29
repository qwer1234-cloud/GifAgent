"""Drive the workbench client through real route validation and the SQLite services."""
from contextlib import closing
import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import workbench
from app.services.preference_schema import apply_preference_schema
from app.services.workbench_schema import apply_search_schema, apply_collections_schema
from app.ui.tabs import collections


@pytest.fixture
def library(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"

    def connect():
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return db

    with closing(connect()) as db:
        apply_preference_schema(db)
        apply_search_schema(db)
        apply_collections_schema(db)
        monkeypatch.setattr(workbench, "get_library_conn", connect)
        with closing(TestClient(app)) as client:
            monkeypatch.setattr(collections, "API_BASE", "")
            monkeypatch.setattr(httpx, "get", lambda url, timeout: client.get(url))
            monkeypatch.setattr(httpx, "post", lambda url, timeout, **kw: client.post(url, **kw))
            yield db


def test_create_collection_keeps_form_criteria_and_exposes_the_full_id(library):
    result = collections._create_collection("A & B", "evening", "sky, blue", 7, 0.8)
    assert result[0].startswith("Created"), result
    row = library.execute("SELECT * FROM collections").fetchone()
    assert row["target_count"] == 7 and row["diversity_weight"] == 0.8
    query = json.loads(row["search_query_json"])
    assert query["text"] == "evening" and query["tags"] == ["sky", "blue"]
    _, table, current_id = result
    assert current_id == row["collection_id"] and current_id in table
    assert "A &amp; B" in table


@pytest.mark.parametrize("total", [0, 3, 24, 25, 73])
def test_search_slider_is_valid_even_when_hidden(total, monkeypatch):
    from app.ui.tabs import search

    def reply(url, **kw):
        return httpx.Response(200, request=httpx.Request("POST", url), json={"total": total, "items": []})

    monkeypatch.setattr(httpx, "post", reply)
    _, _, update, count, _ = search._search("", "", "", 0, 0, "", "", "", 1)
    assert count == total
    assert update["maximum"] > 1
    assert update["visible"] == (total > 24)
    if update["visible"]:
        assert update["maximum"] == (total + 23) // 24


def test_missing_preview_preserves_gallery_index_without_serving_the_movie(tmp_path, monkeypatch):
    from app.ui.tabs import search
    from PIL import Image

    source = tmp_path / "source.mp4"
    source.write_bytes(b"not a thumbnail")
    thumbnail = tmp_path / "preview.png"
    Image.new("RGB", (10, 10)).save(thumbnail)
    items = [
        {"candidate_id": "a", "source_video_path": str(source), "preview_path": None},
        {"candidate_id": "b", "preview_path": str(thumbnail)},
    ]
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(
        200, request=httpx.Request("POST", url), json={"total": 2, "items": items},
    ))
    gallery, _, _, _, state = search._search("", "", "", 0, 0, "", "", "", 1)
    assert len(gallery) == 2 and state == items
    assert isinstance(gallery[0][0], Image.Image) and "No preview" in gallery[0][1]
    assert gallery[1][0] == str(thumbnail)


def test_refresh_and_export_conflicts_are_actionable(library, tmp_path):
    _, _, current_id = collections._create_collection("no version", "", "", 3, 0.5)
    assert "No version" in collections._do_export(current_id, str(tmp_path / "export"))
    assert not (tmp_path / "export").exists()
    assert collections._do_freeze(current_id).startswith("Frozen")
    assert "frozen" in collections._do_refresh(current_id)
    assert "404" in collections._do_refresh("missing")


def test_collection_failure_and_no_collections_are_distinct(library, monkeypatch):
    assert "No collections" in collections._list_collections_ui()

    def offline(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    table = collections._list_collections_ui()
    assert "failed" in table.lower() and "No collections" not in table
