import numpy as np
import pytest


def _clip(ts: float, score: float) -> dict:
    return {
        "start_ts": ts,
        "end_ts": ts,
        "gif_worthiness": score,
        "best_frame": {"timestamp": ts},
    }


def test_temporal_dedup_keeps_highest_scored_clip_per_time_window():
    from app.services.clip_dedup import temporal_dedup_clips

    clips = [
        _clip(10, 0.70),
        _clip(14, 0.90),
        _clip(30, 0.60),
        _clip(37, 0.80),
    ]

    deduped = temporal_dedup_clips(clips, min_gap_s=8)

    assert [c["best_frame"]["timestamp"] for c in deduped] == [14, 37]


def test_temporal_dedup_can_be_disabled():
    from app.services.clip_dedup import temporal_dedup_clips

    clips = [_clip(10, 0.70), _clip(14, 0.90)]

    assert temporal_dedup_clips(clips, min_gap_s=0) == clips


def test_embedding_dedup_without_gap_collapses_distant_caption_twins():
    from app.services.clip_dedup import embedding_dedup_clips

    clips = [_clip(10, 0.70), _clip(200, 0.60)]
    embeddings = [[1.0, 0.0], [1.0, 0.0]]

    kept, groups = embedding_dedup_clips(
        clips, embeddings, threshold=0.9, max_gap_s=0,
    )

    assert [c["best_frame"]["timestamp"] for c in kept] == [10]
    assert groups[0]["duplicates"] == [1]


def test_embedding_dedup_max_gap_keeps_distant_caption_twins():
    from app.services.clip_dedup import embedding_dedup_clips

    clips = [_clip(10, 0.70), _clip(200, 0.60)]
    embeddings = [[1.0, 0.0], [1.0, 0.0]]

    kept, groups = embedding_dedup_clips(
        clips, embeddings, threshold=0.9, max_gap_s=15,
    )

    assert [c["best_frame"]["timestamp"] for c in kept] == [10, 200]
    assert groups == []


def test_embedding_dedup_max_gap_still_collapses_nearby_twins():
    from app.services.clip_dedup import embedding_dedup_clips

    clips = [_clip(10, 0.70), _clip(12, 0.60)]
    embeddings = [[1.0, 0.0], [1.0, 0.0]]

    kept, _groups = embedding_dedup_clips(
        clips, embeddings, threshold=0.9, max_gap_s=15,
    )

    assert [c["best_frame"]["timestamp"] for c in kept] == [10]


@pytest.mark.parametrize(
    "bad",
    [None, [], [None, 0], [True, 0], ["1", 0], [[1], [0]], [0, 0], [float("nan"), 0],
     [float("inf"), 1], [1e40, 1], [1e20, 1]],
)
def test_bad_embedding_never_discards_a_candidate_or_hides_valid_duplicates(bad):
    from app.services.clip_dedup import embedding_dedup_clips

    clips = [_clip(10 + i, 0.9 - 0.1 * i) for i in range(5)]
    kept, groups = embedding_dedup_clips(
        clips, [bad, [1, 0], [0, 1], bad, np.array([1, 0])], threshold=0.94, max_gap_s=15,
    )
    # The two invalid positions are kept, including the highest-ranked one.
    assert kept == clips[:4]
    assert groups == [{"keeper": 1, "duplicates": [4], "max_sim": pytest.approx(1.0)}]


def test_different_embedding_dimensions_do_not_compare():
    from app.services.clip_dedup import embedding_dedup_clips

    clips = [_clip(10, 0.8), _clip(12, 0.7)]
    assert embedding_dedup_clips(clips, [[1, 0], [1, 0, 0]], threshold=0.94) == (clips, [])


def test_gap_filter_precedes_cosine_and_keeps_exact_endpoint(monkeypatch):
    from app.services import clip_dedup

    calls = []
    original = clip_dedup._cosine_similarity

    def count(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(clip_dedup, "_cosine_similarity", count)
    clips = [_clip(ts, 1) for ts in (0, 15, 30.00001, 60)]
    kept, groups = clip_dedup.embedding_dedup_clips(
        clips, [[1, 0]] * 4, threshold=0.99, max_gap_s=15
    )
    assert kept == [clips[0], clips[2], clips[3]]
    assert groups == [{"keeper": 0, "duplicates": [1], "max_sim": 1.0}]
    assert len(calls) == 1


def test_caching_norms_preserves_float32_threshold_and_first_keeper(monkeypatch):
    from app.services import clip_dedup

    vectors = np.array([[0.3, 0.7], [1, 0], [0.2, 0.8]], dtype=np.float32)
    similarity = float(np.dot(vectors[0], vectors[2]) / (
        float(np.linalg.norm(vectors[0]) * np.linalg.norm(vectors[2])) + 1e-8
    ))
    calls = []
    original = np.linalg.norm

    def count(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(np.linalg, "norm", count)
    clips = [_clip(0, 0.87), _clip(5, 0.86), _clip(100, 0.85)]
    kept, groups = clip_dedup.embedding_dedup_clips(clips, vectors, threshold=similarity)
    assert kept == clips[:2]
    assert groups == [{"keeper": 0, "duplicates": [2], "max_sim": similarity}]
    assert len(calls) == 3


def test_nonfinite_similarity_does_not_count_as_a_duplicate(monkeypatch):
    from app.services import clip_dedup

    monkeypatch.setattr(clip_dedup, "_cosine_similarity", lambda *args: float("nan"))
    clips = [_clip(10, 0.8), _clip(12, 0.7)]
    vectors = [[1, 0], [0, 1]]
    assert clip_dedup.embedding_dedup_clips(clips, vectors, threshold=0.94) == (clips, [])
    with pytest.raises(ValueError, match="finite"):
        clip_dedup.embedding_dedup_clips(clips, vectors, threshold=float("nan"))
