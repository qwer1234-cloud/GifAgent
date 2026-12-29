from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image
import pytest


@pytest.fixture
def library(tmp_path, monkeypatch):
    db = tmp_path / "favorites.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE favorite_gifs(favorite_id TEXT, candidate_id TEXT, full_path TEXT, created_at TEXT);
            CREATE TABLE candidate_gifs(candidate_id TEXT, artifact_path TEXT, source_video_path TEXT,
                                        start_sec REAL, end_sec REAL);
        """)
        for number, color in enumerate(("red", "blue", "green", "missing"), start=1):
            image = tmp_path / f"{color}.gif"
            if color != "missing":
                Image.new("RGB", (32, 24), color).save(image, save_all=True,
                    append_images=[Image.new("RGB", (32, 24), "white")], duration=[1000, 5])
            conn.execute("INSERT INTO candidate_gifs VALUES(?,?,?,?,?)",
                         (str(number), str(image), color + ".mp4", 1.0, 5.0))
            if color != "green":
                path = str(image) if color != "blue" else str(tmp_path / "moved.webp")
                conn.execute("INSERT INTO favorite_gifs VALUES(?,?,?,?)",
                             ("fav-" + color, str(number), path, str(number)))
    monkeypatch.setenv("GIFAGENT_LIBRARY_DB", str(db))
    monkeypatch.setenv("GIFAGENT_FAVORITE_SEARCH_CACHE", str(tmp_path / "cache"))
    return tmp_path, db


def test_lists_only_accessible_current_favorites_before_pagination(library):
    from app.services import favorite_search

    folder, _ = library
    assert [f["favorite_id"] for f in favorite_search.list_favorites(limit=1)] == ["fav-blue"]
    assert [f["favorite_id"] for f in favorite_search.list_favorites(limit=1, offset=1)] == ["fav-red"]
    blue, = favorite_search.list_favorites(query="BLUE")
    assert blue["path"] == str(folder / "blue.gif")
    assert blue["candidate_id"] == "2"
    assert blue["start_sec"] == 1.0
    assert favorite_search.get_favorite_by_candidate("2") == blue
    with pytest.raises(ValueError):
        favorite_search.get_favorite_by_candidate("3")
    assert favorite_search.list_favorites(query="green") == []
    with pytest.raises(ValueError):
        favorite_search.get_favorite("fav-missing")
    with pytest.raises(ValueError):
        favorite_search.get_favorite("3")


def test_same_path_replacement_changes_source_identity(tmp_path):
    from app.services.favorite_search import source_sha256

    source = tmp_path / "source.mkv"
    source.write_bytes(b"abcdef")
    assert source_sha256(source) == hashlib.sha256(b"abcdef").hexdigest()
    replacement = tmp_path / "other"
    replacement.write_bytes(b"abcdeF")
    replacement.replace(source)
    assert source_sha256(source) == hashlib.sha256(b"abcdeF").hexdigest()


@pytest.fixture
def model_search(library, monkeypatch):
    from app.services import favorite_search

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required for media sampling")
    folder, db = library
    source = folder / "unseen.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=32x24:r=8:d=6",
        "-f", "lavfi", "-i", "color=green:s=32x24:r=8:d=6", "-f", "lavfi", "-i", "color=blue:s=32x24:r=8:d=6",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0", "-c:v", "mpeg4", str(source),
    ], capture_output=True, check=True, timeout=30)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    worker = importlib.import_module("qwen_search_worker")
    inference = importlib.import_module("qwen_rank_embed")
    model = folder / "model"
    (model / "scripts").mkdir(parents=True)
    (model / "scripts/qwen3_vl_embedding.py").write_text("# fixture")
    (model / "model.safetensors").write_bytes(b"fixture weight identity")
    (model / "config.json").write_text('{"model_type":"qwen3_vl","text_config":{"hidden_size":2048}}')
    calls = []
    def load_model(path):
        calls.append(path)
        return object()

    monkeypatch.setattr(inference, "load_model", load_model)

    def encode(model, clips):
        vectors = np.zeros((len(clips), 2048), np.float32)
        for row, clip in enumerate(clips):
            vectors[row, :3] = np.mean([np.asarray(frame).mean(axis=(0, 1)) for frame in clip], axis=0)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    monkeypatch.setattr(inference, "encode_videos", encode)
    monkeypatch.setattr(worker, "BLOCK_WINDOWS", 2)

    def call(payload, progress):
        with TemporaryDirectory(dir=folder) as scratch:
            request = Path(scratch) / "request.json"
            response = Path(scratch) / "response.json"
            request.write_text(json.dumps(payload), encoding="utf8")
            worker.run(model, request, response)
            return json.loads(response.read_text(encoding="utf8"))

    monkeypatch.setattr(favorite_search, "_call_worker", call)
    return favorite_search, worker, source, model, calls


def test_query_uses_only_selected_favorite_and_reuses_the_whole_video_index(model_search):
    service, worker, source, model, calls = model_search
    red = service.search_favorite("fav-red", str(source), top_k=3)
    assert red["video_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert red["index_window_count"] == 5
    assert red["index_cache_hit"] is False
    assert red["matches"][0]["start_sec"] == 0
    assert red["matches"][0]["end_sec"] == 6
    assert red["matches"][0]["score"] > 0.99
    for row in red["matches"]:
        assert row["favorite_id"] == "fav-red"
        assert row["candidate_id"] == "1"
    for i, row in enumerate(red["matches"]):
        assert all(row["end_sec"] <= other["start_sec"] or other["end_sec"] <= row["start_sec"]
                   for other in red["matches"][i + 1:])
    blue = service.search_favorite("fav-blue", str(source))
    assert blue["index_cache_hit"] is True
    assert blue["matches"][0]["start_sec"] == 12
    assert blue["matches"][0]["end_sec"] == blue["duration_sec"] == 18
    assert blue["matches"][0]["favorite_id"] == "fav-blue"
    count = len(calls)
    assert service.search_favorite("fav-blue", str(source)) == blue
    assert len(calls) == count  # a warm search does not load model weights
    (model / "model.safetensors").write_bytes(b"replaced fixture weights")
    changed = service.search_favorite("fav-blue", str(source))
    assert changed["index_cache_hit"] is False
    assert changed["index_version"] != blue["index_version"]


def test_interrupted_index_resumes_completed_blocks_and_repairs_bad_vectors(model_search, monkeypatch):
    service, worker, source, _, _ = model_search
    original = worker.sample_windows
    decoded = []

    def interrupted(video, bounds):
        decoded.append(bounds[0][0])
        if len(decoded) == 2:
            raise RuntimeError("inference interrupted")
        return original(video, bounds)

    monkeypatch.setattr(worker, "sample_windows", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        service.search_favorite("fav-red", str(source))
    result = service.search_favorite("fav-red", str(source))
    assert result["matches"][0]["start_sec"] == 0
    assert decoded == [0, 6, 6, 12]
    first_block = next((source.parent / "cache").rglob("00000000.npy"))
    first_block.write_bytes(b"broken numpy file")
    repaired = service.search_favorite("fav-red", str(source))
    assert repaired["matches"] == result["matches"]
    assert repaired["index_cache_hit"] is False
    assert decoded[-1] == 0


def test_parallel_requests_share_one_cold_index(model_search, monkeypatch):
    service, worker, source, _, _ = model_search
    original = worker.sample_windows
    decoded = []

    def capture(video, bounds):
        decoded.append(bounds[0][0])
        return original(video, bounds)

    monkeypatch.setattr(worker, "sample_windows", capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(service.search_favorite, fav, str(source)) for fav in ("fav-red", "fav-blue")]
        results = [job.result(timeout=30) for job in jobs]
    assert decoded == [0, 6, 12]
    assert sorted(result["index_cache_hit"] for result in results) == [False, True]
    assert {result["matches"][0]["start_sec"] for result in results} == {0, 12}


def test_missing_model_never_serves_old_scores_and_changed_favorite_reuses_source(model_search):
    service, _, source, model, _ = model_search
    old = service.search_favorite("fav-red", str(source))
    favorite = Path(old["favorite"]["path"])
    favorite.write_bytes((source.parent / "blue.gif").read_bytes())
    edited = service.search_favorite("fav-red", str(source))
    assert edited["favorite"]["artifact_sha256"] != old["favorite"]["artifact_sha256"]
    assert edited["index_cache_hit"] is True
    assert edited["matches"][0]["start_sec"] == 12
    (model / "model.safetensors").unlink()
    with pytest.raises(ValueError, match="weights"):
        service.search_favorite("fav-red", str(source))


def test_partial_final_window_covers_the_end_and_short_video_uses_one_window(model_search):
    service, _, source, _, _ = model_search
    for length, expected_count in ((2.5, 1), (7.5, 2)):
        cut = source.with_name(f"{length}.mp4")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(18 - length), "-i", str(source),
                        "-t", str(length), "-c:v", "mpeg4", str(cut)], check=True, capture_output=True)
        result = service.search_favorite("fav-blue", str(cut))
        assert result["duration_sec"] == length
        assert result["index_window_count"] == expected_count
        assert result["matches"][0]["end_sec"] == length


def test_weight_replacement_with_preserved_timestamp_invalidates_index(model_search):
    service, _, source, model, _ = model_search
    result = service.search_favorite("fav-blue", str(source))
    weight = model / "model.safetensors"
    previous = weight.stat()
    replacement = model / "next-weight"
    replacement.write_bytes(bytes(previous.st_size))
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(weight)
    changed = service.search_favorite("fav-blue", str(source))
    assert changed["index_version"] != result["index_version"]
    assert changed["index_cache_hit"] is False


def test_worker_rejects_replacement_before_writing_under_old_digest(model_search, monkeypatch):
    service, _, source, _, _ = model_search
    original = source.read_bytes()
    source.write_bytes(original + b"a")
    previous = source.stat()
    call = service._call_worker

    def replace_then_run(payload, progress):
        other = source.with_name("other.mp4")
        other.write_bytes(original + b"b")
        os.utime(other, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        other.replace(source)
        return call(payload, progress)

    monkeypatch.setattr(service, "_call_worker", replace_then_run)
    with pytest.raises(ValueError):
        service.search_favorite("fav-red", str(source))
    assert not list((source.parent / "cache").glob("*/videos/*/*.npy"))
    monkeypatch.setattr(service, "_call_worker", call)
    source.write_bytes(original + b"a")
    restored = service.search_favorite("fav-red", str(source))
    assert restored["index_cache_hit"] is False
    assert restored["matches"][0]["start_sec"] == 0


def test_worker_verifies_content_once_only_when_writing_blocks(model_search, monkeypatch):
    service, worker, source, _, _ = model_search
    verify = worker._verify_video_digest
    calls = []

    def record(*args):
        calls.append(args[0])
        return verify(*args)

    monkeypatch.setattr(worker, "_verify_video_digest", record)
    first = service.search_favorite("fav-red", str(source))
    assert first["index_window_count"] > worker.BLOCK_WINDOWS
    assert service.search_favorite("fav-blue", str(source))["index_cache_hit"]
    assert calls == [source]
