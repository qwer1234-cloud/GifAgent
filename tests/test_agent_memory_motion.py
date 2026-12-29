"""Motion cache contract, with real small animations and isolated files only."""
from __future__ import annotations

from contextlib import closing
from io import BytesIO
import sqlite3

import numpy as np
from PIL import Image, ImageDraw
import pytest

from app.services.agent_memory.motion_cache import cache_path, file_key, read_motion, unpack
from scripts.agent_memory import describe, index


def animation(fmt="WEBP", delays=None):
    delays = delays or [40, 70, 120, 180, 120, 70, 40]
    frames = []
    for n in range(len(delays)):
        image = Image.new("RGB", (120, 80), "gray")
        ImageDraw.Draw(image).ellipse((8*n, 18, 30+8*n, 48), fill="black")
        frames.append(image)
    buf = BytesIO()
    frames[0].save(buf, format=fmt, save_all=True, append_images=frames[1:], duration=delays, loop=0)
    return buf.getvalue()


@pytest.mark.parametrize("fmt", ["GIF", "WEBP"])
def test_true_durations_and_order_are_used(fmt):
    vector = unpack(describe(animation(fmt)))
    assert vector.shape == (22,) and np.isfinite(vector).all()
    assert vector[14] == pytest.approx(.64)
    assert vector[1] > 0
    slow = unpack(describe(animation(fmt, [240]*7)))
    assert slow[14] == pytest.approx(1.68)
    assert slow[1] < vector[1]


def test_still_or_corrupt_motion_is_unavailable_not_zero():
    buf = BytesIO()
    Image.new("RGB", (80, 80), "green").save(buf, format="WEBP")
    with pytest.raises(ValueError):
        describe(buf.getvalue())
    assert unpack(b"\0") is None
    assert unpack(np.full(22, np.inf, np.float32).tobytes()) is None
    assert file_key("id", "//somewhere/clip.gif") is None
    assert file_key("id", None) is None


def test_real_cache_incremental_rebuild_and_invalidation(tmp_path):
    path, clip = tmp_path / "proof.db", tmp_path / "clip.webp"
    clip.write_bytes(animation())
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE candidate_gifs(candidate_id TEXT,artifact_path TEXT)")
        conn.executemany("INSERT INTO candidate_gifs VALUES(?,?)", [("one", str(clip)), ("two", None)])
    original = path.read_bytes()
    result = index(path, workers=1)
    assert result["indexed"] == result["unavailable"] == 1
    assert index(path, workers=1)["reused"] == 1
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        items = [("one", str(clip))]
        cache, state = read_motion(conn, items)
        assert state == "ready" and cache["one"][14] == pytest.approx(.64)
        clip.write_bytes(b"damaged")
        assert read_motion(conn, items) == ({}, "partial")
        assert index(path, workers=1)["failed"] == 1
        assert read_motion(conn, items) == ({}, "partial")
    assert path.read_bytes() == original


def test_unrelated_existing_cache_is_not_modified(tmp_path):
    path = tmp_path / "library.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE candidate_gifs(candidate_id TEXT, artifact_path TEXT)")
    other = cache_path(path)
    with closing(sqlite3.connect(other)) as db:
        db.execute("CREATE TABLE user_data(value TEXT)")
    before = other.read_bytes()
    with pytest.raises(ValueError, match="refusing"):
        index(path, workers=1)
    assert other.read_bytes() == before
