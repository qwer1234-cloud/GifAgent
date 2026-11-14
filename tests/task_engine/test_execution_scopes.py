"""Task-level tools: execution scope registration, load and overlap tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.task_engine.execution_models import (
    ERROR_INVALID_ARGUMENT,
    ERROR_SCOPE_NOT_FOUND,
    ERROR_STORAGE_INTEGRITY_ERROR,
    ExecutionError,
    ScopeSnapshot,
)
from app.task_engine.execution_scopes import (
    load_scope,
    register_scope,
    scopes_overlap,
)
from app.task_engine.repository import TaskRepository
from app.task_engine.schema import connect_task_db


def _make_snapshot(
    tmp_path: Path,
    *,
    namespace: str = "ns-a",
    scope_id: str = "scope-1",
    revision: int = 1,
    clear_output_dir: bool = True,
    max_output: int = 7,
    max_output_per_video: int | None = None,
    video_names: tuple[str, ...] = ("a.mp4", "b.mp4"),
) -> ScopeSnapshot:
    src = tmp_path / f"src-{namespace}-{scope_id}-{revision}"
    src.mkdir(parents=True, exist_ok=True)
    videos: list[str] = []
    for name in video_names:
        p = src / name
        p.write_bytes(b"fake-video-" + name.encode())
        videos.append(str(p))
    base_config: dict = {
        "adaptive": {
            "max_output": max_output,
            "clear_output_dir": clear_output_dir,
        },
        "task_work_dir": str(tmp_path / "work"),
        "export_base_dir": str(tmp_path / "export"),
    }
    return ScopeSnapshot(
        namespace=namespace,
        scope_id=scope_id,
        scope_revision=revision,
        directory=str(src),
        video_paths=tuple(videos),
        extensions=(".mp4",),
        base_config=base_config,
        max_output_per_video=(
            max_output_per_video
            if max_output_per_video is not None
            else max_output
        ),
    )


def test_scope_registration_freezes_safe_config(tmp_path: Path) -> None:
    repo = TaskRepository(connect_task_db(tmp_path / "db.sqlite"))
    snap = _make_snapshot(tmp_path)
    original_config = snap.base_config

    saved = register_scope(repo, snap)

    assert saved.base_config["adaptive"]["clear_output_dir"] is False
    assert saved.scope_digest
    # The caller's config must not be mutated in place.
    assert original_config["adaptive"]["clear_output_dir"] is True

    loaded = load_scope(repo, "ns-a", "scope-1", 1)
    assert loaded.base_config["adaptive"]["clear_output_dir"] is False
    assert loaded.base_config["adaptive"]["max_output"] == 7
    assert loaded.video_paths == saved.video_paths
    assert loaded.directory == saved.directory

    # Mutating a loaded snapshot must not corrupt the persisted copy.
    loaded.base_config["adaptive"]["max_output"] = 999
    again = load_scope(repo, "ns-a", "scope-1", 1)
    assert again.base_config["adaptive"]["max_output"] == 7
    assert again.base_config["adaptive"]["clear_output_dir"] is False


def test_scope_registration_rejects_max_output_mismatch(tmp_path: Path) -> None:
    repo = TaskRepository(connect_task_db(tmp_path / "db.sqlite"))
    snap = _make_snapshot(tmp_path, max_output=7, max_output_per_video=3)
    with pytest.raises(ExecutionError) as exc:
        register_scope(repo, snap)
    assert exc.value.code == ERROR_INVALID_ARGUMENT


def test_scope_snapshot_cannot_be_overwritten(tmp_path: Path) -> None:
    repo = TaskRepository(connect_task_db(tmp_path / "db.sqlite"))
    first = _make_snapshot(tmp_path)
    first_saved = register_scope(repo, first)
    assert first_saved.scope_digest

    # Same (namespace, scope_id, revision) but different content -> integrity
    # error, never a silent overwrite.
    conflicting = _make_snapshot(
        tmp_path, video_names=("a.mp4", "c.mp4"), max_output=9
    )
    with pytest.raises(ExecutionError) as exc:
        register_scope(repo, conflicting)
    assert exc.value.code == ERROR_STORAGE_INTEGRITY_ERROR

    # Same content re-registered is idempotent.
    repeat = _make_snapshot(tmp_path)
    saved_again = register_scope(repo, repeat)
    assert saved_again.scope_digest == first_saved.scope_digest
    # Paths come back normalized (Windows case normalization), not as raw input.
    assert saved_again.video_paths == first_saved.video_paths
    loaded = load_scope(repo, "ns-a", "scope-1", 1)
    assert loaded.base_config["adaptive"]["max_output"] == 7


def test_scope_rejects_empty_or_escape(tmp_path: Path) -> None:
    repo = TaskRepository(connect_task_db(tmp_path / "db.sqlite"))

    empty = _make_snapshot(tmp_path, scope_id="empty", video_names=())
    with pytest.raises(ExecutionError) as exc:
        register_scope(repo, empty)
    assert exc.value.code == ERROR_INVALID_ARGUMENT

    outside_file = tmp_path / "outside.mp4"
    outside_file.write_bytes(b"outside")
    outside = _make_snapshot(tmp_path, scope_id="escape")
    escaped = ScopeSnapshot(
        namespace=outside.namespace,
        scope_id="escape",
        scope_revision=1,
        directory=outside.directory,
        video_paths=(str(outside_file),),
        extensions=outside.extensions,
        base_config=outside.base_config,
        max_output_per_video=outside.max_output_per_video,
    )
    with pytest.raises(ExecutionError) as exc:
        register_scope(repo, escaped)
    assert exc.value.code == ERROR_INVALID_ARGUMENT

    bad_revision = _make_snapshot(tmp_path, scope_id="rev0", revision=0)
    with pytest.raises(ExecutionError) as exc:
        register_scope(repo, bad_revision)
    assert exc.value.code == ERROR_INVALID_ARGUMENT


def test_load_scope_defaults_to_max_revision(tmp_path: Path) -> None:
    repo = TaskRepository(connect_task_db(tmp_path / "db.sqlite"))
    register_scope(repo, _make_snapshot(tmp_path, revision=1, max_output=5))
    register_scope(
        repo, _make_snapshot(tmp_path, revision=2, max_output=6)
    )

    latest = load_scope(repo, "ns-a", "scope-1")
    assert latest.scope_revision == 2
    assert latest.base_config["adaptive"]["max_output"] == 6

    explicit = load_scope(repo, "ns-a", "scope-1", 1)
    assert explicit.scope_revision == 1
    assert explicit.base_config["adaptive"]["max_output"] == 5

    with pytest.raises(ExecutionError) as exc:
        load_scope(repo, "ns-a", "unknown-scope")
    assert exc.value.code == ERROR_SCOPE_NOT_FOUND


def test_load_scope_detects_digest_mismatch(tmp_path: Path) -> None:
    repo = TaskRepository(connect_task_db(tmp_path / "db.sqlite"))
    register_scope(repo, _make_snapshot(tmp_path))

    # Corrupt the stored snapshot content without touching the digest.
    conn = repo.conn
    row = conn.execute(
        "SELECT snapshot_json FROM task_execution_scopes "
        "WHERE namespace='ns-a' AND scope_id='scope-1' AND scope_revision=1"
    ).fetchone()
    payload = json.loads(row["snapshot_json"])
    payload["base_config"]["adaptive"]["max_output"] = 12345
    conn.execute(
        "UPDATE task_execution_scopes SET snapshot_json=? "
        "WHERE namespace='ns-a' AND scope_id='scope-1' AND scope_revision=1",
        (json.dumps(payload),),
    )
    conn.commit()

    with pytest.raises(ExecutionError) as exc:
        load_scope(repo, "ns-a", "scope-1", 1)
    assert exc.value.code == ERROR_STORAGE_INTEGRITY_ERROR


# ---------------------------------------------------------------------------
# Pure path overlap logic (no disk access).
# ---------------------------------------------------------------------------


def _norm(p: str) -> str:
    import os

    return os.path.normcase(os.path.abspath(str(p)))


def test_scopes_overlap_explicit_lists() -> None:
    v1, v2, v3 = "C:/d/v1.mp4", "C:/d/v2.mp4", "C:/d/v3.mp4"
    d = "C:/d"
    # {v1, v2} vs {v2, v3} -> intersect
    assert scopes_overlap(d, (v1, v2), d, (v2, v3)) is True
    # {v1} vs {v2} -> disjoint
    assert scopes_overlap(d, (v1,), d, (v2,)) is False
    # Same file referenced from different directory roots -> reject
    assert scopes_overlap("C:/other", (v1,), d, (v1,)) is True


def test_scopes_overlap_full_directory_rules() -> None:
    v1 = "C:/d/v1.mp4"
    v2 = "C:/d/sub/v2.mp4"
    # Empty list = whole directory: intersects any explicit file inside.
    assert scopes_overlap("C:/d", (), "C:/d", (v1,)) is True
    # Nested full-range directories overlap.
    assert scopes_overlap("C:/d", (), "C:/d/sub", ()) is True
    assert scopes_overlap("C:/d/sub", (), "C:/d", ()) is True
    # Sibling full-range directories do not.
    assert scopes_overlap("C:/d/sub", (), "C:/d/other", ()) is False
    # Subset of a nested full-range directory still intersects the parent.
    assert scopes_overlap("C:/d", (), "C:/d/sub", (v2,)) is True
