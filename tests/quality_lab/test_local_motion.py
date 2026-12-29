import json
from pathlib import Path

import numpy as np
import pytest

from app.quality_lab import local_motion as motion
from app.quality_lab.lighthouse_store import LighthouseStore
from scripts import local_motion_ab
from scripts.local_motion_ab import freeze_sample, publish


def test_local_burst_survives_and_camera_cut_is_suppressed():
    frames = np.zeros((120, motion.HEIGHT, motion.WIDTH), dtype=np.uint8)
    frames[10, :8, :12] = 90
    frames[11, :8, :12] = 190
    frames[12, :8, :12] = 255
    frames[60:] = 200
    rows = np.vstack((np.zeros(3), motion.frame_changes(frames)))
    assert rows[10, 1] == pytest.approx(90 / 255)
    assert rows[10, 0] == pytest.approx(90 / (64 * 255))
    scores, threshold = motion.burst_scores(rows)
    assert threshold == 0.008 and scores[9:15].max() > 0
    assert not scores[48:73].any()
    assert not motion.burst_scores(np.zeros((120, 3)))[0].any()


def test_equal_budget_outside_shared_union_and_quiet_slots_use_control():
    duration = 3000
    proposals = [{"start_s": 25, "end_s": 35, "score": 1}]
    scan = np.zeros((duration * motion.FPS, 3), dtype=np.float32)
    quiet = motion.plan_windows(duration, 7, proposals, scan)
    assert len(quiet["baseline_times"]) == 48
    assert 30 in quiet["common_times"]
    assert quiet["unchanged"] == motion.SLOTS
    # Insert a localized pulse away from the time-only midpoint in each stratum.
    for slot in quiet["slots"]:
        i = int((slot["a"] + 2) * motion.FPS)
        scan[i:i + 3] = [0.004, 0.24, 1 / 64]
    plan = motion.plan_windows(duration, 7, proposals, scan)
    assert plan["unchanged"] == 0
    assert plan["extra_a_times"] == quiet["extra_a_times"]
    for slot in plan["slots"]:
        for arm in ("a", "b"):
            t = slot[arm]
            assert min(abs(t - c) for c in plan["common_times"]) >= motion.WINDOW / 2 + motion.COMMON_PADDING
            assert (slot["slot"] - 1) * duration / 6 <= t - 2 < t + 2 <= slot["slot"] * duration / 6
        assert slot["b"] == pytest.approx(slot["a"] + 2, abs=0.5)
    with pytest.raises(ValueError, match="incomplete"):
        motion.plan_windows(duration, 7, [], scan[:10])


def test_frozen_five_resume_blind_votes_and_net_yield(tmp_path, monkeypatch):
    videos = tmp_path / "input"
    batch = tmp_path / "experiment"
    videos.mkdir()
    batch.mkdir()
    for i in range(8):
        (videos / f"{i}.MP4").write_bytes(bytes([i]))
    (videos / "ignore.txt").write_text("ignored")
    sample = freeze_sample(batch, videos)
    assert sample == freeze_sample(batch, videos)
    assert sample["pool_size"] == 8 and len(set(sample["paths"])) == 5
    plan = {"common_arms": {"A": [10], "B": [10]}, "common_times": [10], "baseline_times": [10],
            "extra_a_times": [20, 40], "extra_b_times": [25, 40], "unchanged": 1, "window_s": 4,
            "slots": [{"a": 20, "b": 25}, {"a": 40, "b": 40}]}
    monkeypatch.setattr(local_motion_ab, "get", lambda key, default: 7)
    monkeypatch.setattr(local_motion_ab, "prepare_plan", lambda *args: plan)
    local_motion_ab.main(batch, videos)
    store = LighthouseStore(batch / "lab")
    sessions = [row["id"] for row in sorted(store.list_sessions(), key=lambda row: row["video_index"])]
    assert motion.batch_result(store, sessions[0]) == {"completed": 0, "videos": 5}
    for i, sid in enumerate(sessions):
        state = store.get_session(sid, "rank")
        assert state["mode"] == "action" and state["progress"] == {"done": 0, "total": 1}
        pair = state["pair"]
        assert set(pair["left"]) == {"url", "context_url"} and "flip" not in pair
        with store._connect() as db:
            raw = json.loads(db.execute("SELECT pairs_json FROM sessions WHERE id=?", (sid,)).fetchone()[0])
        b_wins = "left" if raw["action"][0]["flip"] else "right"
        choice = ["tie", "neither", b_wins, b_wins, b_wins][i]
        store.vote(sid, "action", pair["id"], choice)
    monkeypatch.setattr(local_motion_ab, "prepare_plan", lambda *args: pytest.fail("refreshed frozen windows"))
    local_motion_ab.main(batch, videos)
    assert publish(store, sample, [plan] * 5, 7) == sessions
    assert all(r["done"] == r["total"] == 1 for r in store.list_sessions())
    result = motion.batch_result(store, sessions[0])
    assert (result["completed"], result["judged"], result["kept_a"], result["kept_b"], result["net"]) == (5, 5, 1, 4, 3)
    Path(sample["paths"][0]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        publish(store, sample, [plan] * 5, 7)
