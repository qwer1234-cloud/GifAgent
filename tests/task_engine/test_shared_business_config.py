"""Compatibility at the Quality Lab, worker and stage configuration boundaries."""
from __future__ import annotations

from copy import deepcopy
import sys

import pytest

from app.pipeline.stage_io import _hash_artifact_id
from app.quality_lab import config_builder as lab
from app.task_engine import business_config as shared
from app.task_engine import execution_service, repository
from app.task_engine.artifacts import make_artifact_id
from app.task_engine.execution_config import build_business_config


def test_legacy_imports_and_snapshot_normalization() -> None:
    assert lab.deep_merge is shared.deep_merge
    assert lab.normalize_task_config is shared.normalize_task_config
    assert lab.compute_business_config_hash is shared.compute_business_config_hash
    raw = {
        "config_snapshot": {"adaptive": {"min_duration": 2, "obsolete": True}, "video_paths": ["b.mp4"]},
        "adaptive": {"obsolete": None},
        "video_paths": ["a.mp4"],
        "export_base_dir": "result",
        "config_hash": "historical",
        "limit": 7,
        "_task": {"extensions": "mp4"},
        "_experiment": {"run": "example"},
    }
    original = deepcopy(raw)
    normalized = lab.normalize_task_config(raw)
    assert normalized == {
        "adaptive": {"min_duration": 2},
        "video_paths": ["a.mp4"],
        "export_base_dir": "result",
        "config_hash": "historical",
        "_task": {"extensions": "mp4"},
        "_task_limit": 7,
        "_experiment": {"run": "example"},
    }
    assert shared.compute_business_config_hash(normalized) == (
        "b4b48a3d7c3e531ea09b9369ed261eeff324408721cd45de639f470bcddf905b"
    )
    normalized["adaptive"]["min_duration"] = 8
    normalized["video_paths"].append("extra.mp4")
    assert raw == original


def test_submission_can_normalize_without_quality_lab(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "app.quality_lab.config_builder", None)
    result = build_business_config(
        {"adaptive": {"sample_interval": 8}}, {"config_hash": "stale"},
        video_paths=["a.mp4"], limit=1, extensions="mp4",
    )
    assert result["adaptive"]["sample_interval"] == 8
    assert result["_task"] == {"limit": 1, "extensions": "mp4"}
    assert result["config_hash"] == shared.compute_business_config_hash(result)


@pytest.mark.parametrize("raw, expected", [
    (None, ""), ("", ""), ("{", ""), ("{}", ""), ('{"config_hash":null}', ""),
    ('{"config_hash":"stored"}', "stored"), ('{"config_hash":42}', "42"),
])
def test_replay_uses_the_stored_hash(raw: str | None, expected: str) -> None:
    assert execution_service._config_hash(raw) == expected
    assert repository._config_hash_from_json(raw) == expected


def test_non_object_snapshot_still_fails_at_both_boundaries() -> None:
    for read in (execution_service._config_hash, repository._config_hash_from_json):
        with pytest.raises(AttributeError):
            read("[]")


def test_stage_and_repository_have_the_same_artifact_identity() -> None:
    assert _hash_artifact_id("sample_frames", "folder/a.png", "stage-7") == (
        "52dc333ba06ad85654d19dd2a14778338802f8a836d5aeb4085c0819f4df4ca9"
    )
    for clip in (None, "", "clip-7"):
        assert _hash_artifact_id("gif_file", "frames/帧.webp", "s", clip) == make_artifact_id(
            stage_id="s", artifact_kind="gif_file", clip_id=clip, normalized_path="frames/帧.webp",
        )
