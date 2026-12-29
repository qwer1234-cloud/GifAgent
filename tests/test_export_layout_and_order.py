from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_materialize_preserves_nested_source_folders_and_same_video_names(tmp_path):
    from app.pipeline.stages.materialize import _stage_materialize

    source_root = tmp_path / "Videos"
    export_base = tmp_path / "GIF"
    for category in ("SeriesA", "SeriesB"):
        video = source_root / category / "Season1" / "episode.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"video")
        work = tmp_path / category
        work.mkdir()
        gif = work / "episode@@@001_1000ms-4000ms.gif"
        gif.write_bytes(b"GIF89a" + category.encode())
        result = _stage_materialize(
            str(video), str(work), str(work), {"potplayer_pbf_enabled": False},
            inputs={"gif_file": [{"path": str(gif), "clip_id": category}]},
            config_data={
                "export_base_dir": str(export_base),
                "_export_source_root": str(source_root),
            },
        )
        expected = export_base / "Videos" / category / "Season1" / "episode"
        assert Path(result["formal_export_dir"]) == expected
        assert (expected / gif.name).read_bytes() == gif.read_bytes()
        result_data = json.loads((expected / "episode_result.json").read_text())
        assert Path(result_data["succeeded"][0]["formal_path"]) == expected / gif.name


def test_export_path_rejects_video_outside_selected_root(tmp_path):
    from app.pipeline.stages.materialize import _stage_materialize

    with pytest.raises(ValueError, match="outside"):
        _stage_materialize(
            str(tmp_path / "elsewhere" / "video.mp4"), "unused", str(tmp_path),
            {"potplayer_pbf_enabled": False},
            config_data={
                "export_base_dir": str(tmp_path / "GIF"),
                "_export_source_root": str(tmp_path / "selected"),
            },
        )
    assert not (tmp_path / "GIF").exists()


def test_materialize_without_source_root_keeps_legacy_layout(tmp_path):
    from app.pipeline.stages.materialize import _stage_materialize

    result = _stage_materialize(
        str(tmp_path / "source" / "video.mp4"), "unused", str(tmp_path),
        {"potplayer_pbf_enabled": False},
        config_data={"export_base_dir": str(tmp_path / "GIF")},
    )
    assert Path(result["formal_export_dir"]) == tmp_path / "GIF" / "video"


def _publish_one(tmp_path, suffix, content):
    from app.pipeline.stages.materialize import _stage_materialize

    work = tmp_path / suffix
    work.mkdir(exist_ok=True)
    media = work / "movie.webp"
    media.write_bytes(content)
    return _stage_materialize(
        str(tmp_path / f"movie.{suffix}"), str(work), str(work), {},
        inputs={"gif_file": [{"path": str(media), "clip_id": "clip123456"}]},
        config_data={"export_base_dir": str(tmp_path / "out")},
    )


def test_same_stem_cannot_replace_another_sources_sidecars(tmp_path):
    result = _publish_one(tmp_path, "mp4", b"first")
    directory = Path(result["formal_export_dir"])
    expected = {p.name: p.read_bytes() for p in directory.iterdir()}
    assert set(expected) == {"movie.webp", "movie.pbf", "movie_result.json"}
    with pytest.raises(ValueError, match="another source"):
        _publish_one(tmp_path, "mkv", b"second")
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == expected
    assert _publish_one(tmp_path, "mp4", b"first")["gif_count"] == 1


def test_export_directory_remains_locked_during_copy(tmp_path, monkeypatch):
    import shutil
    from app.services.export_cleanup import ExportDirectoryBusyError

    copy = shutil.copy2

    def pause(src, dst):
        with pytest.raises(ExportDirectoryBusyError):
            _publish_one(tmp_path, "mkv", b"second")
        return copy(src, dst)

    monkeypatch.setattr(shutil, "copy2", pause)
    result = _publish_one(tmp_path, "mp4", b"first")
    assert result["outcome"] == "succeeded"
    assert (Path(result["formal_export_dir"]) / "movie.webp").read_bytes() == b"first"


@pytest.mark.parametrize("previous", [{"video": "movie.mkv"}, {}, {"video_path": None}, []])
def test_legacy_or_unknown_owner_is_protected(tmp_path, previous):
    directory = tmp_path / "out/movie"
    directory.mkdir(parents=True)
    result = directory / "movie_result.json"
    result.write_text(json.dumps(previous))
    bookmarks = directory / "movie.pbf"
    bookmarks.write_bytes(b"old")
    with pytest.raises(ValueError, match="source"):
        _publish_one(tmp_path, "mp4", b"other")
    assert json.loads(result.read_bytes()) == previous
    assert bookmarks.read_bytes() == b"old"
    assert not (directory / "movie.webp").exists()


def test_direct_export_for_the_same_source_can_be_republished(tmp_path):
    directory = tmp_path / "out/movie"
    directory.mkdir(parents=True)
    (directory / "movie_result.json").write_text(json.dumps({"video": str(tmp_path / "movie.mp4")}))
    assert _publish_one(tmp_path, "mp4", b"other")["gif_count"] == 1


@pytest.mark.parametrize("incoming", [b"first", b"other"])
def test_late_external_file_is_never_overwritten(tmp_path, monkeypatch, incoming):
    import hashlib
    import shutil

    copy = shutil.copy2
    original = tmp_path / "out/movie/movie.webp"

    def create_during_copy(src, dst):
        if not original.exists():
            original.write_bytes(b"first")
        return copy(src, dst)

    monkeypatch.setattr(shutil, "copy2", create_during_copy)
    result = _publish_one(tmp_path, "mp4", incoming)
    assert original.read_bytes() == b"first"
    assert result["outcome"] == "succeeded"
    digest = hashlib.sha256(incoming).hexdigest()
    expected = "movie.webp" if incoming == b"first" else f"movie.clip1234.{digest[:12]}.webp"
    published = json.loads((original.parent / "movie_result.json").read_bytes())["succeeded"]
    assert len(published) == 1
    assert published[0]["gif_name"] == expected
    assert Path(published[0]["formal_path"]).read_bytes() == incoming
    assert not list(original.parent.glob("*.tmp"))


def test_legacy_batch_passes_each_relative_parent_to_exporter(monkeypatch, tmp_path):
    from scripts import test_video_batch as batch

    root = tmp_path / "Videos"
    for folder in (root, root / "Series" / "Season1"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "episode.mp4").write_bytes(b"video")
    monkeypatch.setattr(batch, "CHECKPOINT_FILE", str(tmp_path / "checkpoint.json"))
    monkeypatch.setattr(batch, "compute_fingerprint", lambda _path: None)
    commands = []
    monkeypatch.setattr(
        batch.subprocess, "run",
        lambda command, **_kwargs: commands.append(command) or SimpleNamespace(returncode=0),
    )
    assert batch.run_single_directory(str(root), 0, ".mp4", False) == 0
    export_dirs = {
        str(Path(command[command.index("--export-dir") + 1])) for command in commands
    }
    assert export_dirs == {
        str(Path("data/exports/adaptive_test/Videos")),
        str(Path("data/exports/adaptive_test/Videos/Series/Season1")),
    }


def test_clip_export_numbers_follow_time_when_rank_and_completion_order_disagree(
    tmp_path, monkeypatch,
):
    from app.pipeline.stages import gif_clip as stage
    from scripts.test_video_adaptive import _stage_gif_clip

    clips = [
        {"clip_id": "late", "rank": 1, "start_ts": 12.0, "end_ts": 15.0,
         "guarded_export_window": True},
        {"clip_id": "early", "rank": 2, "start_ts": 2.0, "end_ts": 5.0,
         "guarded_export_window": True},
    ]
    monkeypatch.setattr(stage, "_read_upstream_manifest", lambda *_args: {"clips": clips})
    monkeypatch.setattr(stage, "probe_export_duration", lambda _path: 20.0)

    def export(**kwargs):
        Path(kwargs["output_path"]).write_bytes(b"GIF89a")
        return SimpleNamespace(success=True, size_bytes=6, error=None)

    monkeypatch.setattr(stage, "run_webp_export_attempt", export)
    # Export the later, higher-ranked clip first, then retry it after the early one.
    names = []
    for clip_id in ("late", "early", "late"):
        output = _stage_gif_clip(
            str(tmp_path / "movie.mp4"), str(tmp_path), str(tmp_path), str(tmp_path),
            {"gif_fps": 25, "gif_max_width": 320, "min_duration": 2.0, "max_duration": 5.0},
            clip_id=clip_id, inputs={"rank_dedup_manifest": [{"path": "ignored"}]},
        )
        names.append(Path(output["gif_path"]).name)
    assert names == [
        "movie@@@002_12000ms-15000ms.webp",
        "movie@@@001_2000ms-5000ms.webp",
        "movie@@@002_12000ms-15000ms.webp",
    ]
    manifest = json.loads((tmp_path / "gif_clip_late_manifest.json").read_text())
    assert manifest["rank"] == 1
    assert manifest["export_sequence"] == 2
    from app.pipeline.stages.materialize import _stage_materialize

    published = _stage_materialize(
        str(tmp_path / "movie.mp4"), str(tmp_path), str(tmp_path),
        {"potplayer_pbf_enabled": False},
        inputs={
            "gif_file": [{"path": str(tmp_path / names[0]), "clip_id": "late"}],
            "gif_clip_manifest": [{"path": str(tmp_path / "gif_clip_late_manifest.json")}],
        },
        config_data={"export_base_dir": str(tmp_path / "formal")},
    )
    result_data = json.loads(
        (Path(published["formal_export_dir"]) / "movie_result.json").read_text(),
    )
    assert result_data["succeeded"][0]["rank"] == 1
    assert result_data["succeeded"][0]["export_sequence"] == 2


def test_sequences_break_time_ties_by_end_then_clip_identity():
    from app.services.gif_naming import assign_export_sequences

    clips = [
        {"clip_id": cid, "start_ts": 1.0, "end_ts": end, "guarded_export_window": True}
        for cid, end in (("z", 5.0), ("b", 4.0), ("a", 4.0))
    ]
    assign_export_sequences(clips, total_duration_s=10, min_duration_s=2, max_duration_s=5)
    assert [c["export_sequence"] for c in clips] == [3, 2, 1]


def test_sequences_use_actual_bounded_windows_and_keep_ranking():
    from app.services.gif_naming import assign_export_sequences

    clips = [
        {"clip_id": "short", "rank": 1, "best_frame_ts": 10.0,
         "frame_count": 1, "gif_worthiness": 0.0},
        {"clip_id": "long", "rank": 2, "best_frame_ts": 11.0,
         "frame_count": 1, "gif_worthiness": 1.0},
        {"clip_id": "guarded", "rank": 3, "start_ts": 8.0, "end_ts": 12.0,
         "guarded_export_window": True},
    ]
    assign_export_sequences(
        clips, total_duration_s=30, min_duration_s=2, max_duration_s=10,
    )
    # Actual starts: short=9.2, long=7.0, guarded=8.0.
    assert [(c["clip_id"], c["rank"], c["export_sequence"]) for c in clips] == [
        ("short", 1, 3), ("long", 2, 1), ("guarded", 3, 2),
    ]


def test_direct_rank_selection_retains_score_order_and_chronological_filenames(
    tmp_path, monkeypatch,
):
    from app.pipeline.stages import rank_dedup as rank_stage
    from tests.test_adaptive_direct_transition import _run_direct_pipeline_fixture

    monkeypatch.setattr(
        rank_stage, "_rank_pipeline_clips",
        lambda clips, _cfg: sorted(clips, key=lambda c: c["start_ts"], reverse=True),
    )
    result = _run_direct_pipeline_fixture(tmp_path, monkeypatch, max_output=2)
    ranked = result["top_clips"]
    assert [(c["rank"], c["start_ts"], c["export_sequence"]) for c in ranked] == [
        (1, 11.0, 2), (2, 8.0, 1),
    ]
    assert sorted(Path(c["path"]).name for c in result["gif_exports"]) == [
        "source@@@001_8000ms-10000ms.webp", "source@@@002_11000ms-13000ms.webp",
    ]


def test_review_sorts_numeric_times_before_pagination_even_with_reversed_names(
    monkeypatch, tmp_path,
):
    from app.routers import candidates as router
    from tests.test_candidates_api import _insert_candidate, _setup_conn

    folder = tmp_path / "movie"
    folder.mkdir()
    conn = _setup_conn()
    data = [
        ("late", "movie@@@001_120000ms-125000ms.gif", 120, 125),
        ("early-long", "movie@@@002_9s-15s.gif", 9, 15),
        ("early-short", "movie@@@003_9000ms-11000ms.gif", 9, 11),
    ]
    for index, (cid, name, start, end) in enumerate(data):
        path = folder / name
        path.write_bytes(b"GIF89a")
        os.utime(path, (100 - index, 100 - index))
        _insert_candidate(conn, cid, artifact_path=str(path), preview_path=str(path))
        conn.execute(
            "UPDATE candidate_gifs SET start_sec=?, end_sec=? WHERE candidate_id=?",
            (start, end, cid),
        )
    conn.commit()
    monkeypatch.setattr(router, "get_connection", lambda: conn)
    pages = [router.list_candidates(status="all", limit=2, offset=o, folder=str(folder))
             for o in (0, 2)]
    assert [c["candidate_id"] for p in pages for c in p["candidates"]] == [
        "early-short", "early-long", "late",
    ]
    assert pages[0]["has_more"] is True
    assert pages[1]["has_more"] is False


def test_nested_same_name_videos_keep_independent_review_status(monkeypatch, tmp_path):
    from app.routers import candidates as router
    from tests.test_candidates_api import _insert_candidate, _setup_conn

    root = tmp_path / "adaptive_test"
    conn = _setup_conn()
    for series, status in (("SeriesA", "liked"), ("SeriesB", "candidate")):
        gif = root / "Videos" / series / "episode" / "episode@@@001_1000ms-4000ms.gif"
        gif.parent.mkdir(parents=True)
        gif.write_bytes(b"GIF89a" + series.encode())
        _insert_candidate(
            conn, series, status=status, artifact_path=str(gif), preview_path=str(gif),
            start_sec=1, end_sec=4,
        )
    monkeypatch.setattr(router, "get_connection", lambda: conn)
    folders = router.list_candidate_folders(root=str(root), status="all")["folders"]
    by_relative = {f["relative_folder"]: f for f in folders}
    pending = by_relative["Videos/SeriesB/episode"]
    assert pending["status_counts"] == {"candidate": 1}
    assert not pending.get("duplicate_of_rated", False)
    page = router.list_candidates(
        status="candidate", limit=10, offset=0,
        folder=str(root / "Videos" / "SeriesB" / "episode"),
    )
    assert [c["candidate_id"] for c in page["candidates"]] == ["SeriesB"]


def test_nested_same_video_in_repo_and_dist_shares_review_status(monkeypatch, tmp_path):
    from app.routers import candidates as router
    from tests.test_candidates_api import _insert_candidate, _setup_conn

    relative = Path("adaptive_test/Videos/SeriesA/episode/episode@@@001_1000ms-4000ms.gif")
    repo_gif = tmp_path / "repo" / relative
    dist_gif = tmp_path / "dist" / relative
    for gif in (repo_gif, dist_gif):
        gif.parent.mkdir(parents=True)
        gif.write_bytes(b"GIF89a")
    conn = _setup_conn()
    _insert_candidate(
        conn, "rated", status="liked", artifact_path=str(repo_gif), preview_path=str(repo_gif),
        start_sec=1, end_sec=4,
    )
    monkeypatch.setattr(router, "get_connection", lambda: conn)
    page = router.list_candidates(status="all", limit=10, offset=0, folder=str(dist_gif.parent))
    assert page["total"] == 1
    assert page["candidates"][0]["status"] == "liked"
    assert conn.execute("SELECT COUNT(*) FROM candidate_gifs").fetchone()[0] == 1


@pytest.mark.parametrize("times", ["120000ms-125000ms", "120s-125s"])
def test_review_import_sorts_conflict_names_by_their_real_clip_time(
    monkeypatch, tmp_path, times,
):
    from app.routers import candidates as router
    from tests.test_candidates_api import _setup_conn

    folder = tmp_path / "movie"
    folder.mkdir()
    for name in (
        "movie@@@001_1000ms-4000ms.gif",
        f"movie@@@002_{times}.abcdefgh.0123456789ab.webp",
    ):
        (folder / name).write_bytes(b"GIF89a")
    conn = _setup_conn()
    monkeypatch.setattr(router, "get_connection", lambda: conn)
    page = router.list_candidates(status="all", folder=str(folder), limit=10, offset=0)
    assert [(c["start_sec"], c["end_sec"]) for c in page["candidates"]] == [
        (1.0, 4.0), (120.0, 125.0),
    ]
