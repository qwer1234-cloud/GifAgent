from types import SimpleNamespace

import numpy as np
import pytest

loop = pytest.importorskip("app.quality_lab.moviepy_loop", exc_type=ImportError)


def test_match_preserves_action_and_selects_a_better_seam(monkeypatch, tmp_path):
    # A uses frames 8..31. Frames 4 and 35 have an exact match outside A.
    frames = np.random.default_rng(7).integers(0, 256, (40, loop.SIDE, loop.SIDE, 3), dtype=np.uint8)
    frames[35] = frames[4]
    monkeypatch.setattr(loop.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=frames.tobytes()))
    assert loop._match_endpoints(tmp_path / "test.mp4", 1, 4, 5, loop.ActionBoundaryConfig()) == (0.5, 4.5)


def test_score_and_rank_once_for_both_arms(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(loop, "get", lambda key, default: default)
    monkeypatch.setattr(loop, "_duration", lambda _: 96)
    monkeypatch.setattr(loop, "_score_locations", lambda _, times, *args: calls.append(times) or {})
    monkeypatch.setattr(loop, "_rank_windows", lambda _, times, *args, **kw: calls.append(times) or [])
    a, b, metadata = loop.generate_guarded_loops(tmp_path / "test.mp4", 48, tmp_path)
    assert a == b == []
    assert calls == [list(range(1, 96, 2))] * 2
    assert metadata["baseline_times"] == calls[0]


def test_frozen_eight_second_window_can_expand_within_action_limit(monkeypatch, tmp_path):
    original = [{"start_s": 5, "end_s": 13, "score": 0.75}]
    monkeypatch.setattr(loop.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(loop, "_duration", lambda path: 10.0)
    guard = SimpleNamespace(transition_action="keep", guard_error=None, hard_cut_count=0, soft_transition_count=0)
    monkeypatch.setattr(loop, "guard_candidate_window", lambda *args: guard)
    def extend(proxy, start, end, safe_end, policy):
        assert policy.max_duration_s == 20
        assert (start, end) == (1, 9)
        return 0.5, 9.5
    monkeypatch.setattr(loop, "_match_endpoints", extend)
    cfg = {"max_duration": 8, "action_max_duration_s": 20, "transition_guard_enabled": True}
    assert loop.refine_frozen_windows(tmp_path / "source.mp4", original, tmp_path, cfg, 24) == [
        {"start_s": 4.5, "end_s": 13.5, "score": 0.75}]
    guard.hard_cut_count = 1
    assert loop.refine_frozen_windows(tmp_path / "source.mp4", original, tmp_path, cfg, 24) == original
