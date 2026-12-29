from pathlib import Path

from app.quality_lab import lighthouse_engine as engine
from scripts.lighthouse_worker import predict_chunks


def test_round_two_freezes_baseline_and_adds_uniform_and_semantic_points():
    proposals = [
        {"start_s": 2, "end_s": 4, "score": 0.8},
        {"start_s": 2.1, "end_s": 4.1, "score": 0.7},
        {"start_s": 70, "end_s": 72, "score": 0.6},
    ]
    a, b, meta = engine._sample_arms(90, 7, 4, proposals, 2)
    assert meta["baseline_times"] == [7, 35, 56, 84]
    assert len(meta["extra_a_times"]) == len(meta["extra_b_times"]) == 2
    assert a == sorted(meta["baseline_times"] + meta["extra_a_times"])
    assert b == sorted(meta["baseline_times"] + [3, 71])
    assert meta["requested_extra"] == 2
    short_a, short_b, short_meta = engine._sample_arms(12, 7, 12, proposals)
    assert len(short_a) == len(short_b) == 2
    assert short_meta["baseline_times"] == [7]
    assert len(short_meta["extra_a_times"]) == len(short_meta["extra_b_times"]) == 1
    assert engine._sample_arms(12, 7, 12, [])[0:2] == ([7], [7])


def test_semantic_candidates_reject_invalid_and_baseline_frame_duplicates():
    proposals = [
        {"start_s": 6.9995, "end_s": 7.001, "score": 10},
        {"start_s": float("nan"), "end_s": 9, "score": 9},
        {"start_s": -10, "end_s": -2, "score": 8},
        {"start_s": 10, "end_s": 12, "score": 7},
    ]
    a, b, meta = engine._sample_arms(30, 7, 2, proposals, 3)
    assert len(meta["extra_a_times"]) == len(meta["extra_b_times"]) == 1
    assert meta["extra_b_times"] == [11]
    assert len(a) == len(b)


def test_baseline_collision_does_not_suppress_usable_semantic_point():
    proposals = [
        {"start_s": 6, "end_s": 8, "score": 10},  # center equals baseline 7
        {"start_s": 6, "end_s": 9, "score": 9},
    ]
    _, b, meta = engine._sample_arms(90, 7, 4, proposals, 1)
    assert meta["extra_b_times"] == [7.5]
    assert len(b) == 5


def test_uniform_extra_does_not_round_to_video_endpoint():
    assert engine._uniform_extras(0.001, [0.0005], 1) == []


def test_semantic_centers_deduplicate_after_rounding_and_skip_endpoint_rounding():
    concentric = [
        {"start_s": 20, "end_s": 40, "score": 10},
        {"start_s": 29, "end_s": 31, "score": 9},
    ]
    assert engine._proposal_times(concentric, 60, 2) == [30]

    endpoint = [
        {"start_s": 9.9994, "end_s": 10, "score": 10},
        {"start_s": 4, "end_s": 6, "score": 9},
    ]
    assert engine._proposal_times(endpoint, 10, 2) == [5]


def test_shrinking_keeps_highest_scored_semantic_candidate(monkeypatch):
    monkeypatch.setattr(engine, "_uniform_extras", lambda _duration, _baseline, _count: [20])
    proposals = [
        {"start_s": 69, "end_s": 71, "score": 10},
        {"start_s": 2, "end_s": 4, "score": 9},
    ]
    _, b, meta = engine._sample_arms(90, 7, 4, proposals, 2)
    assert meta["extra_b_times"] == [70]
    assert len(b) == 5


def test_uniform_extras_cover_timeline_when_grid_gaps_tie():
    baseline = [float(t) for t in range(7, 175, 7)]
    points = engine._uniform_extras(175, baseline, 6)
    assert len(points) == 6
    assert points[0] < 175 / 3
    assert 175 / 3 < points[2] < 2 * 175 / 3
    assert points[-1] > 2 * 175 / 3


def test_generate_scores_shared_frames_once_and_uses_same_ranker(tmp_path, monkeypatch):
    timestamps = []
    def score(_video, samples, _work, _cfg, _snapshot):
        timestamps.extend(samples)
        return {ts: {"timestamp": ts} for ts in samples}

    monkeypatch.setattr(engine, "_duration", lambda _: 90)
    monkeypatch.setattr(engine, "_official_predictions", lambda *args: [{"start_s": 2, "end_s": 4, "score": 1}])
    monkeypatch.setattr(engine, "_score_locations", score)
    monkeypatch.setattr(engine, "_rank_windows", lambda _, times, scored, *rest: [scored[t] for t in times])
    monkeypatch.setattr(engine, "extract_config", lambda _: {"sample_interval": 7})
    a, b, metadata = engine.generate_windows(tmp_path / "source.mp4", "jump", 4, tmp_path, extra_budget=1)
    assert len(a) == len(b) == 5
    assert len(timestamps) == len(set(timestamps)) == 6
    assert {"timestamp": 3} in b and {"timestamp": 3} not in a
    assert metadata["requested_extra"] == 1
    assert list(tmp_path.iterdir()) == []


def test_chunk_offsets_are_source_relative_and_predictions_clamp_to_duration(tmp_path, monkeypatch):
    chunks = []
    def ffmpeg(command, **kwargs):
        chunks.append((float(command[command.index("-ss") + 1]), float(command[command.index("-t") + 1])))
        Path(command[-1]).touch()
    monkeypatch.setattr("scripts.lighthouse_worker.subprocess.run", ffmpeg)

    class Predictor:
        def encode_video(self, path):
            assert Path(path).is_file()
            return "encoded"
        def predict(self, query, encoded):
            assert (query, encoded) == ("jump", "encoded")
            return {"pred_relevant_windows": [[-1, 12, 1]], "pred_saliency_scores": []}

    proposals = predict_chunks(Predictor(), tmp_path / "source.mp4", 231, "jump", tmp_path)
    assert chunks == [(0, 120), (110, 120), (220, 11)]
    assert [(p["start_s"], p["end_s"]) for p in proposals] == [(0, 12), (110, 122), (220, 231)]
    assert not list(tmp_path.iterdir())
