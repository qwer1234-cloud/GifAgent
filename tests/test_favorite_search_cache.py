"""Favorite search cache integrity with synthetic identities and orthogonal vectors."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    worker = importlib.import_module("qwen_search_worker")
    inference = importlib.import_module("qwen_rank_embed")
    cache = SimpleNamespace(root=tmp_path / "缓存", decoded=[], references=[], checks=[],
                            version="v1", duration=15.0, worker=worker,
                            model_version=worker._model_version)
    monkeypatch.setattr(worker, "_model_version", lambda _: cache.version)
    monkeypatch.setattr(worker, "_probe_duration", lambda _: cache.duration)
    monkeypatch.setattr(worker, "BLOCK_WINDOWS", 2)
    monkeypatch.setattr(inference, "load_model", lambda _: object())
    verify = worker._verify_video_digest

    def check(*args):
        cache.checks.append(args[0])
        verify(*args)

    def sample(video, bounds):
        cache.decoded.append(bounds[0][0])
        offset = 2 if video.read_bytes() == b"second" else 0
        return [(int(lo // 3) + offset) % 4 for lo, _ in bounds]

    def reference(stream):
        value = int(stream.read())
        cache.references.append(value)
        return value

    def encode(_, clips):
        vectors = np.zeros((len(clips), 2048), np.float32)
        for i, clip in enumerate(clips):
            vectors[i, clip] = 1
        return vectors

    monkeypatch.setattr(worker, "_verify_video_digest", check)
    monkeypatch.setattr(worker, "sample_windows", sample)
    monkeypatch.setattr(inference, "animation_frames", reference)
    monkeypatch.setattr(inference, "encode_videos", encode)

    def search(video=b"first", favorite=b"0"):
        source = tmp_path / video.decode()
        source.write_bytes(video)
        ref = tmp_path / favorite.decode()
        ref.write_bytes(favorite)
        request, response = tmp_path / "request.json", tmp_path / "response.json"
        stat = source.stat()
        request.write_text(json.dumps({
            "video": str(source), "video_sha256": hashlib.sha256(video).hexdigest(),
            "video_size": stat.st_size, "video_mtime_ns": stat.st_mtime_ns,
            "favorite_path": str(ref), "favorite_sha256": hashlib.sha256(favorite).hexdigest(),
            "cache": str(cache.root), "top_k": 1,
        }), encoding="utf8")
        worker.run(tmp_path, request, response)
        return json.loads(response.read_bytes())

    cache.search = search
    cache.block = lambda i, film=b"first": (
        cache.root / cache.version / "videos" / hashlib.sha256(film).hexdigest() / f"{i:08d}.npy"
    )
    cache.ref = lambda value: cache.root / cache.version / "favorites" / (hashlib.sha256(value).hexdigest() + ".npy")
    return cache


@pytest.mark.parametrize("damage", ["swap", "different-video", "different-version", "row-swap", "unverified"])
def test_recompute_only_unverified_windows(cache, damage):
    expected = cache.search()
    first, second = cache.block(0), cache.block(2)
    assert expected["matches"][0]["start_sec"] == 0
    if damage == "swap":
        a, b = first.read_bytes(), second.read_bytes()
        first.write_bytes(b)
        second.write_bytes(a)
    elif damage == "different-video":
        cache.search(video=b"second")
        first.write_bytes(cache.block(0, b"second").read_bytes())
    elif damage == "different-version":
        cache.version = "v2"
        cache.search()
        first.write_bytes(cache.block(0).read_bytes())
        cache.version = "v1"
    elif damage == "row-swap":
        # Flip two unit vectors without altering any other bytes, file size or mtime.
        stat = first.stat()
        data = first.read_bytes()
        a, b = (v.tobytes() for v in np.load(first, allow_pickle=False))
        assert a + b in data
        first.write_bytes(data.replace(a + b, b + a, 1))
        os.utime(first, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    else:
        np.save(first, np.load(second, allow_pickle=False))
    cache.decoded.clear()
    cache.checks.clear()
    result = cache.search()
    assert result["matches"] == expected["matches"]
    assert result["index_cache_hit"] is False
    assert cache.decoded == ([0, 6] if damage == "swap" else [0])
    assert len(cache.checks) == 1
    assert cache.search()["index_cache_hit"] is True
    assert len(cache.checks) == 1


def test_cross_favorite_copy_reencodes_only_reference(cache):
    expected = cache.search()
    assert cache.search(favorite=b"2")["matches"][0]["start_sec"] == 6
    cache.ref(b"0").write_bytes(cache.ref(b"2").read_bytes())
    result = cache.search()
    assert result["matches"] == expected["matches"]
    assert result["index_cache_hit"] is True
    assert cache.references == [0, 2, 0]
    assert cache.decoded == [0, 6] and len(cache.checks) == 1


def test_favorite_decodes_the_hashed_bytes_even_if_original_changes(cache, tmp_path, monkeypatch):
    inference = importlib.import_module("qwen_rank_embed")
    original = inference.animation_frames

    def overwrite_before_decode(stream):
        (tmp_path / "0").write_bytes(b"1")
        return original(stream)

    monkeypatch.setattr(inference, "animation_frames", overwrite_before_decode)
    first = cache.search()
    # search() restores the original bytes. A poisoned key would persist a
    # hit at 3 seconds even though the request and file hashes now match.
    replay = cache.search()
    assert first["matches"] == replay["matches"]
    assert replay["matches"][0]["start_sec"] == 0
    assert replay["index_cache_hit"] is True
    assert cache.references == [0]
    assert cache.decoded == [0, 6] and len(cache.checks) == 1


def test_cold_reference_spills_once_and_closes_the_snapshot_after_decode_failure(cache, monkeypatch):
    inference = importlib.import_module("qwen_rank_embed")
    rolled = []

    class TinySpool(cache.worker.SpooledTemporaryFile):
        def __init__(self, **kwargs):
            super().__init__(**{**kwargs, "max_size": 1})

        def rollover(self):
            super().rollover()
            rolled.append(self)

    def failed_decode(snapshot):
        assert snapshot.read() == b"00"
        raise ValueError("decode interrupted")

    monkeypatch.setattr(cache.worker, "SpooledTemporaryFile", TinySpool)
    with monkeypatch.context() as patch:
        patch.setattr(inference, "animation_frames", failed_decode)
        with pytest.raises(ValueError, match="decode interrupted"):
            cache.search(favorite=b"00")
    assert len(rolled) == 1 and rolled[0].closed
    assert not cache.ref(b"00").exists()
    assert cache.search(favorite=b"00")["index_cache_hit"] is False
    assert cache.search(favorite=b"00")["index_cache_hit"] is True
    assert len(rolled) == 2 and all(stream.closed for stream in rolled)
    assert cache.references == [0] and len(cache.checks) == 1


def test_large_tokenizer_digest_reused_until_file_identity_changes(cache, tmp_path, monkeypatch):
    tokenizer = tmp_path / "tokenizer.json"
    tokenizer.write_bytes(b"0" * ((1 << 20) + 1))
    original = cache.worker._encoding_asset_digest(tokenizer)
    with monkeypatch.context() as patch:
        patch.setattr(cache.worker, "hashlib", SimpleNamespace(
            sha256=lambda: pytest.fail("unchanged large tokenizer rehashed"),
        ))
        assert cache.worker._encoding_asset_digest(tokenizer) == original
    stamp = tokenizer.stat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"1" * stamp.st_size)
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    replacement.replace(tokenizer)
    assert cache.worker._encoding_asset_digest(tokenizer) != original


@pytest.mark.parametrize("relative", ["config.json", "scripts/qwen3_vl_embedding.py"])
@pytest.mark.parametrize("replace", [False, True], ids=["in-place", "replacement"])
def test_model_metadata_change_with_preserved_size_and_mtime(cache, tmp_path, monkeypatch, relative, replace):
    model = tmp_path / "mock-model"
    (model / "scripts").mkdir(parents=True)
    (model / "model.safetensors").write_bytes(b"unused")
    (model / "scripts/qwen3_vl_embedding.py").write_bytes(b"# version 0")
    (model / "config.json").write_bytes(b'{"version":0}')
    monkeypatch.setattr(cache.worker, "_model_version", lambda _: cache.model_version(model))
    first = cache.search()
    assert cache.search()["index_cache_hit"] is True
    old_files = {p: p.read_bytes() for p in (cache.root / first["index_version"]).rglob("*.npy")}
    assert len(old_files) == 3
    target = model / relative
    before = target.stat()
    updated = target.with_suffix(".replacement") if replace else target
    updated.write_bytes(target.read_bytes().replace(b"0", b"1"))
    os.utime(updated, ns=(before.st_atime_ns, before.st_mtime_ns))
    if replace:
        updated.replace(target)
    assert (target.stat().st_size, target.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    changed = cache.search()
    assert changed["index_version"] != first["index_version"]
    assert changed["index_cache_hit"] is False
    assert cache.search()["index_cache_hit"] is True
    assert cache.decoded == [0, 6, 0, 6] and len(cache.checks) == 2
    assert cache.references == [0, 0]
    assert all(p.read_bytes() == old for p, old in old_files.items())


def test_changed_final_window_repairs_only_its_block_even_with_same_row_count(cache):
    original = cache.search()
    cache.duration = 14.5
    shorter = cache.search()
    assert shorter["index_window_count"] == original["index_window_count"] == 4
    assert shorter["index_cache_hit"] is False
    assert cache.decoded == [0, 6, 6]
    assert cache.search()["index_cache_hit"] is True


def test_matching_checksum_does_not_replace_embedding_validation(cache):
    expected = cache.search()
    path = cache.ref(b"0")
    np.save(path, np.zeros(2048, np.float32))
    data = path.read_bytes()
    path.write_bytes(data + cache.worker._cache_digest(("favorite", cache.version, path.stem), data))
    result = cache.search()
    assert result["matches"] == expected["matches"]
    assert cache.references == [0, 0] and cache.decoded == [0, 6]


def test_resume_after_windows_replace_error_keeps_prior_versions_and_complete_blocks(cache, monkeypatch):
    legacy = cache.root / "legacy" / "untouched.npy"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    replace = Path.replace

    def fail(src, dst):
        if Path(dst) == cache.block(2):
            raise PermissionError("held open")
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail)
        with pytest.raises(PermissionError):
            cache.search()
    assert cache.block(0).exists() and not cache.block(2).exists()
    assert not list(cache.root.rglob("*.tmp"))
    assert cache.search()["index_cache_hit"] is False
    assert cache.search()["index_cache_hit"] is True
    assert cache.decoded == [0, 6, 6] and cache.references == [0]
    assert legacy.read_bytes() == b"legacy"
