import hashlib
import subprocess
from types import SimpleNamespace

import pytest

from app import config
from app.services.favorite_search_quality import check_favorite_search_hits


@pytest.fixture
def hit():
    return {"hit_id": "match-1", "start_s": 0.25, "end_s": 2.25}


def test_rechecks_the_exact_search_window_with_the_quality_pipeline(monkeypatch, tmp_path, hit):
    video = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=10:d=3",
         "-c:v", "mpeg4", str(video)], check=True, timeout=30,
    )
    monkeypatch.setattr(config, "_config", {
        "quality_moe": {"enabled": True, "repairability": {"enabled": False}},
    })
    # The transition scanner includes an endpoint sample in its analysis.
    monkeypatch.setattr("app.services.favorite_search_quality.guard_candidate_window",
                        lambda *args: SimpleNamespace(transition_action="trim",
                                                      boundaries=[SimpleNamespace(timestamp_s=hit["end_s"])]))
    result = check_favorite_search_hits(video, [hit], expected_sha256=hashlib.sha256(video.read_bytes()).hexdigest())
    item, = result["items"]
    assert result["enabled"] and result["report_only"]
    assert (item["hit_id"], item["start_s"], item["end_s"]) == ("match-1", 0.25, 2.25)
    assert item["decision"] in {"KEEP_AS_IS", "KEEP_FOR_REPAIR", "REVIEW", "ABSTAIN", "REJECT"}
    assert item["input_hash"] and item["decision"] != "DISABLED"
    assert item["cut_times"] == [] and item["transition_action"] == "keep"
    with pytest.raises(ValueError, match="原片"):
        check_favorite_search_hits(video, [hit], expected_sha256="0" * 64)


def test_disabled_check_is_explicit_without_starting_model(monkeypatch, tmp_path, hit):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"source")
    monkeypatch.setattr(config, "_config", {"quality_moe": {"enabled": False}, "vlm": {"base_url": "auto"}})
    result = check_favorite_search_hits(video, [hit])
    assert not result["enabled"]
    assert result["items"][0]["decision"] == "DISABLED"
    with pytest.raises(ValueError):
        check_favorite_search_hits(video, [hit, hit])
    with pytest.raises(ValueError):
        check_favorite_search_hits(video, [{**hit, "end_s": float("inf")}])
