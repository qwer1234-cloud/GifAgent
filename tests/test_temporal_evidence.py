"""Shared cached temporal scan coverage."""

from __future__ import annotations

from pathlib import Path
import weakref

import cv2
import numpy as np
import pytest

from app.services.temporal_evidence import (
    TemporalEvidenceCache,
    TemporalMediaError,
    TemporalPairEvidence,
    TemporalScanConfig,
    _pair,
)
from app.services.transition_guard import guard_candidate_window
from tests.test_transition_guard import BASE_CFG


FPS = 8
FRAME_SIZE = (160, 90)


def _frame(seed: int, index: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    image = rng.integers(20, 220, (FRAME_SIZE[1], FRAME_SIZE[0], 3), dtype=np.uint8)
    for x in range(0, FRAME_SIZE[0], 16):
        cv2.line(image, (x, 0), (x, FRAME_SIZE[1] - 1), (255, 255, 255), 1)
    for y in range(0, FRAME_SIZE[1], 15):
        cv2.line(image, (0, y), (FRAME_SIZE[0] - 1, y), (0, 0, 0), 1)
    cv2.rectangle(image, (index % 100, 24), (index % 100 + 24, 58), (0, 255, 255), -1)
    return image


def _write_cache_video(path: Path, *, hard_cut: bool, fps: int = FPS) -> Path:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, FRAME_SIZE)
    assert writer.isOpened()
    try:
        for index in range(48):
            writer.write(_frame(1 if not hard_cut or index < 24 else 2, index))
    finally:
        writer.release()
    return path


def test_overlapping_scans_decode_only_missing_samples(tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "motion.mp4", hard_cut=False)
    cache = TemporalEvidenceCache()
    config = TemporalScanConfig(fps=8.0, width=160, motion_compensation=True)

    first = cache.scan(video, 0.0, 4.0, config)
    decoded_after_first = cache.decoded_frame_count
    second = cache.scan(video, 2.0, 6.0, config)

    assert first.frames
    assert second.frames
    assert cache.decoded_frame_count < decoded_after_first * 2
    assert [frame.sample_index for frame in first.frames] == list(range(33))
    assert [frame.sample_index for frame in second.frames] == list(range(16, 48))


def test_frame_features_are_reused_only_along_new_pairs(monkeypatch, tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "features.mp4", hard_cut=True)
    cache = TemporalEvidenceCache()
    config = TemporalScanConfig(fps=8, width=160)
    histograms, edges = [], []

    def track(operation, outputs):
        def measured(*args, **kwargs):
            result = operation(*args, **kwargs)
            outputs.append(weakref.ref(result))
            # At most the two endpoints of the current pair may be live.
            assert sum(ref() is not None for ref in outputs) <= 2
            return result
        return measured

    monkeypatch.setattr(cv2, "calcHist", track(cv2.calcHist, histograms))
    monkeypatch.setattr(cv2, "Canny", track(cv2.Canny, edges))
    for start, end, expected in (
        (1, 2, 9),       # Eight consecutive new pairs share seven endpoints.
        (0, 3, 18),      # The cached middle breaks reuse into two runs.
        (0, 3, 0),       # All pairs already cached.
        (3, 3.125, 2),   # A new scan starts fresh even at a shared endpoint.
        (4, 4, 0),       # A single frame has no pair.
    ):
        histograms.clear()
        edges.clear()
        evidence = cache.scan(video, start, end, config)
        assert evidence.frames
        assert len(histograms) == len(edges) == expected
        assert all(ref() is None for ref in histograms + edges)


@pytest.mark.parametrize("source_fps", [4, 24])
def test_reused_features_match_per_pair_pixel_metrics(tmp_path: Path, source_fps: int) -> None:
    video = _write_cache_video(tmp_path / "metrics.mp4", hard_cut=True, fps=source_fps)
    cache = TemporalEvidenceCache()
    config = TemporalScanConfig(fps=8, width=160, motion_compensation=False)
    duration = 48 / source_fps
    cache.scan(video, duration / 4, duration / 2, config)
    evidence = cache.scan(video, 0, duration, config)
    assert len(evidence.pairs) > 2
    for before, after, pair in zip(evidence.frames[:-1], evidence.frames[1:], evidence.pairs, strict=True):
        histograms = []
        for frame in (before, after):
            hist = cv2.calcHist([frame.hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
            cv2.normalize(hist, hist)
            histograms.append(hist)
        assert pair.histogram_distance == cv2.compareHist(*histograms, cv2.HISTCMP_BHATTACHARYYA)
        assert pair.edge_distance == np.mean(cv2.Canny(before.gray, 60, 140) != cv2.Canny(after.gray, 60, 140))


def test_standalone_pair_matches_the_cached_scan(tmp_path: Path) -> None:
    """Offline callers that decode their own frames still get a single evidence object."""
    video = _write_cache_video(tmp_path / "pair.mp4", hard_cut=True)
    scan = TemporalEvidenceCache().scan(video, 0, 1, TemporalScanConfig(fps=8, width=160))
    standalone = _pair(scan.frames[1], scan.frames[2], True)
    assert isinstance(standalone, TemporalPairEvidence)
    cached = scan.pairs[1]
    assert standalone.timestamp_s == cached.timestamp_s
    assert standalone.histogram_distance == cached.histogram_distance
    assert standalone.edge_distance == cached.edge_distance
    np.testing.assert_array_equal(standalone.residual_map, cached.residual_map)


def test_revisiting_an_earlier_rank_window_reuses_the_same_frames(tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "rank-cache.mp4", hard_cut=True, fps=12)
    cfg = TemporalScanConfig(fps=4.0, width=160)
    cache = TemporalEvidenceCache()
    keep = cache.scan(video, 0, 2.5, cfg)
    cache.scan(video, 1.6, 3.5, cfg)
    decoded = cache.decoded_frame_count
    actual = cache.scan(video, 0, 2.5, cfg)
    assert cache.decoded_frame_count == decoded
    assert [f.sample_index for f in keep.frames] == [f.sample_index for f in actual.frames]
    for a, b in zip(keep.frames, actual.frames, strict=True):
        np.testing.assert_array_equal(a.gray, b.gray)
        np.testing.assert_array_equal(a.hsv, b.hsv)
    assert ([p.compensated_residual for p in actual.pairs]
            == [p.compensated_residual for p in keep.pairs])


def test_sparse_scan_materializes_only_selected_frames(monkeypatch, tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "sparse.mp4", hard_cut=False, fps=24)
    real_capture = cv2.VideoCapture
    materialized = []

    class CountingCapture:
        def __init__(self, *args):
            self.inner = real_capture(*args)

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def read(self):
            ok, frame = self.inner.read()
            if ok:
                materialized.append(True)
            return ok, frame

        def retrieve(self):
            ok, frame = self.inner.retrieve()
            if ok:
                materialized.append(True)
            return ok, frame

    monkeypatch.setattr(cv2, "VideoCapture", CountingCapture)
    evidence = TemporalEvidenceCache().scan(video, 0.0, 1.5, TemporalScanConfig(fps=4))
    assert [frame.sample_index for frame in evidence.frames] == list(range(7))
    assert len(materialized) == len(evidence.frames)


def test_precomputed_evidence_matches_direct_transition_scan(tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "hard-cut.mp4", hard_cut=True)
    cache = TemporalEvidenceCache()
    evidence = cache.scan(video, 0.0, 6.0, TemporalScanConfig(fps=8.0, width=320, motion_compensation=True))

    direct = guard_candidate_window(video, 0.0, 6.0, 1.0, BASE_CFG)
    shared = guard_candidate_window(video, 0.0, 6.0, 1.0, BASE_CFG, temporal_evidence=evidence)

    assert shared.transition_action == direct.transition_action
    assert shared.hard_cut_count == direct.hard_cut_count
    assert shared.segments == direct.segments


def test_low_source_fps_hard_cut_still_produces_transition_pairs(tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "hard-cut-4fps.mp4", hard_cut=True, fps=4)
    cache = TemporalEvidenceCache()
    evidence = cache.scan(video, 0.0, 10.0, TemporalScanConfig(fps=8.0, width=320, motion_compensation=True))

    result = guard_candidate_window(video, 0.0, 10.0, 1.0, BASE_CFG, temporal_evidence=evidence)

    assert len(evidence.frames) == 41
    assert len(evidence.pairs) == 40
    assert result.transition_action == "split"
    assert result.hard_cut_count >= 1


def test_slice_keeps_only_frames_and_pairs_in_requested_window(tmp_path: Path) -> None:
    evidence = TemporalEvidenceCache().scan(
        _write_cache_video(tmp_path / "slice.mp4", hard_cut=False), 0.0, 6.0,
        TemporalScanConfig(fps=8.0, width=160),
    ).slice(2.0, 4.0)

    assert all(2.0 - 1e-6 <= item.timestamp_s <= 4.0 + 1e-6 for item in evidence.frames)
    assert all(2.0 - 1e-6 <= item.timestamp_s <= 4.0 + 1e-6 for item in evidence.pairs)


def test_resample_selects_deterministic_source_indexes(tmp_path: Path) -> None:
    evidence = TemporalEvidenceCache().scan(
        _write_cache_video(tmp_path / "resample.mp4", hard_cut=False), 0.0, 6.0,
        TemporalScanConfig(fps=8.0, width=160),
    )
    sampled = evidence.resample(4.0)

    assert [item.sample_index for item in sampled.frames] == list(range(0, 48, 2))


def test_scan_retries_one_failed_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "retry.mp4", hard_cut=False)
    real_capture = cv2.VideoCapture
    calls = 0

    class FailedCapture:
        def isOpened(self) -> bool:
            return False

        def release(self) -> None:
            pass

    def capture(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return FailedCapture() if calls == 1 else real_capture(*args, **kwargs)

    monkeypatch.setattr(cv2, "VideoCapture", capture)
    result = TemporalEvidenceCache().scan(video, 0.0, 1.0, TemporalScanConfig(fps=8.0, width=160))
    assert result.frames
    assert calls >= 2


def test_scan_retries_partial_decode_until_all_available_samples_are_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    video = _write_cache_video(tmp_path / "partial-retry.mp4", hard_cut=False)
    real_capture = cv2.VideoCapture
    calls = 0

    class PartialCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.inner = real_capture(*args, **kwargs)
            self.reads = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self.inner, name)

        def grab(self) -> bool:
            self.reads += 1
            return False if self.reads > 3 else self.inner.grab()

    def capture(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return PartialCapture(*args, **kwargs) if calls == 1 else real_capture(*args, **kwargs)

    monkeypatch.setattr(cv2, "VideoCapture", capture)
    evidence = TemporalEvidenceCache().scan(video, 0.0, 2.0, TemporalScanConfig(fps=8.0, width=160))

    assert calls == 2
    assert [frame.sample_index for frame in evidence.frames] == list(range(17))


def test_scan_raises_typed_error_after_two_unreadable_attempts(tmp_path: Path) -> None:
    path = tmp_path / "not-a-video.mp4"
    path.write_text("not media", encoding="utf-8")
    with pytest.raises(TemporalMediaError):
        TemporalEvidenceCache().scan(path, 0.0, 1.0, TemporalScanConfig())


def test_ffmpeg_fallback_when_opencv_cannot_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video = _write_cache_video(tmp_path / "ffmpeg-fallback.mp4", hard_cut=False)

    class FailedCapture:
        def isOpened(self) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr(cv2, "VideoCapture", lambda *args, **kwargs: FailedCapture())
    evidence = TemporalEvidenceCache().scan(
        video, 0.0, 1.0, TemporalScanConfig(fps=8.0, width=160)
    )
    assert evidence.frames
    assert [frame.sample_index for frame in evidence.frames] == list(range(9))
