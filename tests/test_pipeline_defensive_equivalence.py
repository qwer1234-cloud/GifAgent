"""Boundary cases kept when simplifying frame scoring and quality evidence."""
from unittest.mock import Mock

import httpx
import pytest

from app.pipeline import scoring
from app.pipeline.quality_bridge import _enrich_quality_assessment, _quality_evidence_hash
from app.quality_moe.models import ExpertEvidence


@pytest.mark.parametrize(
    ("schema", "raw", "attempts"),
    [
        ("full", 'Result: {"gif_worthiness":75,"caption":"short"}', 1),
        ("score", '[{"gif_worthiness":75}]', 1),
        ("full", '[{"gif_worthiness":75}]', 3),
        ("full", "invalid JSON", 3),
    ],
)
def test_vlm_preserves_retry_and_caption_rules(monkeypatch, schema, raw, attempts):
    url = "http://localhost"
    response = httpx.Response(200, request=httpx.Request("POST", url), json={"response": raw})
    post = Mock(return_value=response)
    monkeypatch.setattr(scoring.httpx, "post", post)

    payload, error = scoring._score_vlm_frame(
        url, "stub", b"frame", "prompt", {}, 0.5, 1.0, "frame.jpg",
        schema=schema, retry_delay_s=0,
    )
    assert post.call_count == attempts
    if attempts == 3:
        assert payload is None and error
        if raw == "invalid JSON":
            assert error.endswith("raw='invalid JSON' after 3 attempt(s)")
    else:
        assert error is None
        assert payload["gif_worthiness"] == 0.75
        assert payload["caption"] == ("short" if schema == "full" else "")
        assert ("_quality_errors" in payload) == (schema == "full")


@pytest.mark.parametrize("workers", [1, 3])
def test_equal_timestamps_keep_input_order_and_failed_frames(workers):
    def score(frame):
        if frame["id"] == 1:
            raise ValueError("frame failed")
        return {}, None

    frames = [{"timestamp": 1.5, "id": index} for index in range(3)]
    items = scoring._score_frames_concurrent(frames, score_one=score, workers=workers)
    assert [item.frame for item in items] == frames
    assert [item.error for item in items] == [None, "frame failed", None]


def test_quality_keeps_evidence_hashes_separate_from_usable_scores():
    evidence = [
        {"status": "UNAVAILABLE", "scores": {"score": 0.0}},
        {"status": "AVAILABLE", "scores": {"a": 0.25, "b": 0.75, "invalid": True}},
        {"status": "AVAILABLE", "signal_family": "repair_delta", "scores": {"a": 0.8}},
    ]
    result = _enrich_quality_assessment({"evidence": [None, *evidence], "repair": "invalid"})
    assert result["evidence_hashes"] == [_quality_evidence_hash(item) for item in evidence]
    assert result["current_quality"] == 0.5
    assert result["recoverable_quality"] == 0.8
    assert result["selected_recipe_id"] is None


def test_invalid_prompt_hash_is_still_rejected():
    with pytest.raises(ValueError, match="prompt_hash must be a string or None"):
        ExpertEvidence("c", "v1", "expert", "v1", "technical", "AVAILABLE", prompt_hash=123)
