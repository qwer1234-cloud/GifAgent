import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import numpy as np
import pytest

import app.db
from app.services import favorite_rank


@pytest.fixture
def bank(tmp_path, monkeypatch):
    db = tmp_path / "library.db"
    monkeypatch.delenv("GIFAGENT_LIBRARY_DB", raising=False)
    monkeypatch.setattr(app.db, "DB_PATH", str(db))
    video = tmp_path / "Ｍy-Video.mp4"
    video.write_bytes(b"source video")
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE favorite_gifs(candidate_id INTEGER, full_path TEXT);
            CREATE TABLE candidate_gifs(candidate_id INTEGER, artifact_path TEXT,
                source_video_path TEXT, source_video_sha256 TEXT);
        """)
    return db, video


def add_ref(db, index, filename, source, checksum, *, artifact=None, favorite=True):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO candidate_gifs VALUES(?,?,?,?)", (index, artifact, source, checksum))
        if favorite:
            conn.execute("INSERT INTO favorite_gifs VALUES(?,?)", (index, str(filename)))


def test_dotted_name_is_normalized_without_losing_the_last_component():
    assert favorite_rank._source_name(r"D:\movies\Titles.Part2") == "titlespart2"
    assert favorite_rank._source_name(r"D:\movies\Titles.Part2.MP4") == "titlespart2"


def test_reads_current_favorites_and_excludes_same_source_and_duplicate_content(bank):
    db, video = bank
    first = db.parent / "first.gif"
    first.write_bytes(b"first")
    second = db.parent / "second.gif"
    second.write_bytes(b"second")
    missing = str(db.parent / "missing.gif")
    add_ref(db, 1, first, "own-by-hash.mp4", hashlib.sha256(video.read_bytes()).hexdigest())
    add_ref(db, 2, first, r"D:\movies\my video.mkv", "other")
    add_ref(db, 3, first, "one.mkv", "one")
    add_ref(db, 4, first, "duplicate.mkv", "duplicate")
    add_ref(db, 5, missing, "two.mkv", "two", artifact=str(second))
    add_ref(db, 6, missing, "unavailable.mkv", "unavailable")
    add_ref(db, 7, second, "unfavorited.mkv", "unfavorited", favorite=False)
    assert [r["source"] for r in favorite_rank._read_references(db, video, [{"source_video_sha256": None}])] == ["one", "two"]
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM favorite_gifs WHERE candidate_id IN (3,4)")
    assert [r["source"] for r in favorite_rank._read_references(db, video, [{}])] == ["two"]


@pytest.mark.parametrize("separate_favorite_library", [False, True])
def test_applied_preserves_zero_and_fallback_preserves_base_order(bank, monkeypatch, separate_favorite_library):
    db, video = bank
    active_db = db
    if separate_favorite_library:
        active_db = db.parent / "working-data" / "library.db"
        monkeypatch.setattr(app.db, "DB_PATH", str(active_db))
        monkeypatch.setenv("GIFAGENT_LIBRARY_DB", str(db))
    for index in range(3):
        ref = db.parent / f"favorite-{index}.gif"
        ref.write_bytes(bytes([index]))
        add_ref(db, index, ref, f"source-{index}.mp4", str(index))
    clips = [{"final_score": 0.0, "score": 1}, {"final_score": 0.0}]
    vectors = np.eye(2048, dtype=np.float32)[:2]
    sources = ["0", "1", "2"]
    def embed(_video, _windows, refs, cache):
        assert [r["source"] for r in refs] == sources
        assert cache.parent == active_db.parent
        return vectors, vectors[[1, 1, 1]], sources

    monkeypatch.setattr(favorite_rank, "_embed", embed)
    windows = [(0, 1), (2, 4)]
    ordered, info = favorite_rank.rerank_with_favorites(clips, video_path=video, windows=windows)
    assert info["status"] == "applied"
    assert ordered[0]["favorite_rank_score"] == pytest.approx(0.65)
    assert ordered[1]["score"] == 1
    assert [clip["final_score"] for clip in ordered] == [0.0, 0.0]
    monkeypatch.setattr(
        favorite_rank, "_embed", lambda *_: (vectors * np.nan, vectors[[1, 1, 1]], sources)
    )
    ordered, info = favorite_rank.rerank_with_favorites(clips, video_path=video, windows=windows)
    assert ordered is clips
    assert info == {"status": "fallback", "reason": "invalid favorite embedding matrix"}


def test_worker_ignores_bad_reference_reuses_cache_and_detects_deleted_files(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "rank_worker_test", Path(__file__).resolve().parents[1] / "scripts/qwen_rank_worker.py"
    )
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    fake_model = tmp_path / "model"
    fake_model.mkdir()
    calls = []
    vector = np.eye(2048, dtype=np.float32)[0]

    def decode(stream):
        content = stream.read()
        calls.append(content)
        if content == b"bad":
            raise OSError("bad file")
        return [content]

    monkeypatch.setitem(sys.modules, "qwen_rank_embed", SimpleNamespace(
        __file__=__file__, load_model=lambda *_: object(), animation_frames=decode,
        encode_video=lambda *_: vector, sample_frames=lambda *_: [],
    ))
    refs = []
    for index, content in enumerate((b"a", b"b", b"c", b"bad")):
        path = tmp_path / f"{index}.gif"
        path.write_bytes(content)
        refs.append(dict(path=str(path), digest=hashlib.sha256(content).hexdigest(), source=str(index)))
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "cache": str(tmp_path / "cache"), "video": "unused.mp4", "windows": [[0, 1]],
        "revision": "test", "refs": refs,
    }))
    response = tmp_path / "response.npz"
    worker.run(fake_model, request, response)
    with np.load(response) as payload:
        assert payload["sources"].tolist() == ["0", "1", "2"]
    worker.run(fake_model, request, response)
    assert calls == [b"a", b"b", b"c", b"bad", b"bad"]
    cached = next((tmp_path / "cache").rglob(refs[1]["digest"] + ".npy"))
    cached.write_bytes(b"PK\x03\x04truncated")
    worker.run(fake_model, request, response)
    assert calls[-2:] == [b"b", b"bad"]
    np.testing.assert_array_equal(np.load(cached, allow_pickle=False), vector)
    Path(refs[0]["path"]).unlink()
    with pytest.raises(ValueError, match="three independent decodable"):
        worker.run(fake_model, request, response)


def test_empty_bank_falls_back_without_starting_worker(bank, monkeypatch):
    _, video = bank

    def unexpected(*args):
        pytest.fail("worker started with an empty favorite bank")

    monkeypatch.setattr(favorite_rank, "_embed", unexpected)
    clips = [{"final_score": 1}, {"final_score": 0}]
    result, info = favorite_rank.rerank_with_favorites(
        clips, video_path=video, windows=[(0, 1), (1, 2)]
    )
    assert result is clips
    assert info["status"] == "fallback"
    assert "accessible favorite sources" in info["reason"]
