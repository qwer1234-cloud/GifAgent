from pathlib import Path

import pytest


def test_identity_index_resolves_shared_parent_once(monkeypatch, tmp_path):
    from app.services.candidate_identity import build_clip_identity_index, clip_identity_keys

    folder = tmp_path / "historical"
    rows = [dict(artifact_path=str(folder / f"clip{i}.gif"), start_sec=i,
                 end_sec=i + 1, status="candidate") for i in range(30)]
    expected = {key: row for row in rows for key in clip_identity_keys(
        row["artifact_path"], row["start_sec"], row["end_sec"])}
    original = Path.resolve
    calls = []

    def resolve(path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert build_clip_identity_index(rows) == expected
    assert calls.count(folder) == 1
    build_clip_identity_index(rows)
    assert calls.count(folder) == 2  # No stale cross-request cache.


def test_artifact_resolution_reuses_missing_parent(monkeypatch, tmp_path):
    from app.routers.candidates import _resolve_artifact_path

    folder = tmp_path / "missing" / "video"
    cache = {}
    original = Path.resolve
    calls = []

    def resolve(path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    for i in range(30):
        path = folder / f"clip{i}.gif"
        assert _resolve_artifact_path(str(path), parent_cache=cache) == original(path)
    assert calls == [folder]


def test_cached_artifact_resolution_follows_file_symlink(tmp_path):
    from app.routers.candidates import _resolve_artifact_path

    target = tmp_path / "actual.gif"
    target.write_bytes(b"gif")
    alias = tmp_path / "alias.gif"
    try:
        alias.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    assert _resolve_artifact_path(str(alias), parent_cache={}) == target.resolve()
    target.unlink()
    assert _resolve_artifact_path(str(alias), parent_cache={}) == target.resolve()


def test_new_scan_observes_directory_link_retarget(tmp_path):
    from app.routers.candidates import _resolve_artifact_path

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(first, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    path = str(alias / "missing.gif")
    assert _resolve_artifact_path(path, parent_cache={}) == first / "missing.gif"
    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    assert _resolve_artifact_path(path, parent_cache={}) == second / "missing.gif"
