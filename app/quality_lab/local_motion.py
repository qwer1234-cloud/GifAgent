"""Blind trial of extra short-action proposals outside common sampling coverage."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, Any

import numpy as np

from app.services.lighthouse import _spread, plan_lighthouse_union

if TYPE_CHECKING:
    from app.quality_lab.lighthouse_store import LighthouseStore

PROTOCOL = "local_motion_v1"
UPSTREAM_REVISION = "f2a37f9097efe67f2a948c25e5ba61f598a3ec76"
BASE_POINTS = 48
SLOTS = 6
FPS = 6
WIDTH, HEIGHT = 96, 64
WINDOW = 4.0
COMMON_PADDING = 8.0
QUESTION = "哪些片段里有一个清楚、完整、值得保留的短动作？仅有切镜、镜头移动或字幕变化时，可跳过。"


def frame_changes(frames: np.ndarray) -> np.ndarray:
    """Adjacent grayscale frames: global MAE, strongest 8x8 tile and affected tile fraction."""
    delta = np.abs(np.diff(frames.astype(np.int16), axis=0))
    tiles = delta.reshape(-1, 8, HEIGHT // 8, 8, WIDTH // 8).mean(axis=(2, 4), dtype=np.float32) / 255
    local = tiles.max(axis=(1, 2))
    global_mae = tiles.mean(axis=(1, 2))
    area = (tiles >= 0.5 * local[:, None, None]).mean(axis=(1, 2))
    return np.column_stack((global_mae, local, area)).astype(np.float32)


def scan_motion(video: Path, duration: float) -> np.ndarray:
    """Decode one bounded-memory, time-aligned scan. Carry the boundary frame between batches."""
    filters = f"setpts=PTS-STARTPTS,fps={FPS}:start_time=0,scale={WIDTH}:{HEIGHT}:flags=area,format=gray"
    command = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "4", "-i", str(video),
               "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", filters, "-f", "rawvideo", "pipe:1"]
    rows = [np.zeros((1, 3), dtype=np.float32)]
    previous = None
    frame_size = WIDTH * HEIGHT
    with TemporaryFile() as errors, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors) as proc:
        assert proc.stdout is not None  # stdout=PIPE
        try:
            while chunk := proc.stdout.read(64 * frame_size):
                if len(chunk) % frame_size:
                    raise ValueError("incomplete motion scan frame")
                data = np.frombuffer(chunk, np.uint8).reshape(-1, HEIGHT, WIDTH)
                frames = data if previous is None else np.concatenate((previous, data))
                if len(frames) > 1:
                    rows.append(frame_changes(frames))
                previous = data[-1:].copy()
        finally:
            proc.stdout.close()
        if proc.wait():
            errors.seek(0)
            raise ValueError(f"motion scan failed: {errors.read(600).decode(errors='replace')}")
    changes = np.concatenate(rows)
    if previous is None or abs(len(changes) / FPS - duration) > max(1, duration * 0.005):
        raise ValueError("motion scan did not cover the source timeline")
    return changes


def burst_scores(changes: np.ndarray) -> tuple[np.ndarray, float]:
    global_mae, local, area = changes.T
    if len(changes) < 2:
        return np.zeros(len(changes), dtype=np.float32), 0.008
    threshold = float(np.clip(4 * np.median(np.maximum(global_mae[1:], local[1:])), 0.008, 0.08))
    localized = (local >= threshold) & (local > 2.5 * global_mae) & (area <= 0.25)
    strength = np.where(localized, local - global_mae, 0)
    # Require change over two consecutive intervals. Reward a brief burst above its surroundings.
    sustained = np.minimum(strength, np.maximum(np.r_[0, strength[:-1]], np.r_[strength[1:], 0]))
    radius = int(WINDOW * FPS / 2)
    neighborhood = np.lib.stride_tricks.sliding_window_view(
        np.pad(strength, radius, mode="edge"), 2 * radius + 1
    )
    scores = np.maximum(0, sustained - neighborhood.mean(axis=1) - threshold / 3)
    cuts = np.lib.stride_tricks.sliding_window_view(
        np.pad(global_mae > 0.14, radius), 2 * radius + 1
    ).any(axis=1)
    return np.where(cuts, 0, scores), threshold


def plan_windows(
    duration: float, interval: int, proposals: list[dict[str, Any]], changes: np.ndarray,
) -> dict[str, Any]:
    if not math.isfinite(duration) or duration <= 0 or interval <= 0:
        raise ValueError("invalid source duration or sampling interval")
    if (changes.ndim != 2 or changes.shape[1] != 3 or not np.isfinite(changes).all()
            or abs(len(changes) / FPS - duration) > max(1, duration * 0.005)):
        raise ValueError("invalid or incomplete motion scan")
    grid = list(range(interval, int(duration), interval))
    arms = plan_lighthouse_union(duration, grid, proposals, base_budget=BASE_POINTS)
    common = sorted(set(arms["A"]) | set(arms["B"]))
    # Compare time placement in the same sixth. Both windows must clear the common sample neighborhoods.
    times = np.arange(len(changes)) / FPS
    anchors = np.array([0.0, *common, duration])
    idx = np.searchsorted(anchors, times).clip(1, len(anchors) - 1)
    distance = np.minimum(times - anchors[idx - 1], anchors[idx] - times)
    scores, threshold = burst_scores(changes)
    slots = []
    for slot in range(SLOTS):
        left, right = duration * slot / SLOTS, duration * (slot + 1) / SLOTS
        candidates = np.flatnonzero((times - WINDOW / 2 >= left) & (times + WINDOW / 2 <= right)
                                    & (distance >= COMMON_PADDING + WINDOW / 2))
        if not candidates.size:
            continue
        clear = np.minimum(distance[candidates], np.minimum(times[candidates] - left, right - times[candidates]))
        a = int(candidates[np.argmax(clear)])
        b = int(candidates[np.argmax(scores[candidates])])
        detected = bool(scores[b] > 0)
        slots.append({"slot": slot + 1, "a": float(times[a]), "b": float(times[b] if detected else times[a]),
                      "local_peak": detected, "signal": float(scores[b])})
    return {"common_arms": arms, "common_times": common, "baseline_times": _spread(grid, BASE_POINTS) or [duration / 2],
            "slots": slots, "extra_a_times": [s["a"] for s in slots],
            "extra_b_times": [s["b"] for s in slots], "threshold": threshold, "duration": duration,
            "fps": FPS, "window_s": WINDOW, "common_padding_s": COMMON_PADDING,
            "unchanged": sum(s["a"] == s["b"] for s in slots), "upstream_revision": UPSTREAM_REVISION}


def batch_result(store: LighthouseStore, session_id: str) -> dict[str, Any]:
    from app.quality_lab.lighthouse_store import SessionNotFound

    with store._connect() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT sampling_json FROM sessions WHERE id=? AND protocol=?",
                         (session_id, PROTOCOL)).fetchone()
        if not row:
            raise SessionNotFound(session_id)
        target = json.loads(row["sampling_json"])
        completed, kept_a, kept_b, both, neither, judged = 0, 0, 0, 0, 0, 0
        per_video = []
        for item in db.execute("SELECT id,video_name,sampling_json,pairs_json FROM sessions WHERE protocol=?", (PROTOCOL,)):
            meta = json.loads(item["sampling_json"])
            if meta["batch_id"] != target["batch_id"]:
                continue
            pairs = json.loads(item["pairs_json"])["action"]
            votes = db.execute("SELECT pair_id,choice FROM votes WHERE session_id=? AND mode='action'",
                               (item["id"],)).fetchall()
            if len(votes) != len(pairs):
                continue
            summary = store._summary("action", pairs, votes)
            a = summary["arms"]["A"]["wins"] + summary["tie"]
            b = summary["arms"]["B"]["wins"] + summary["tie"]
            kept_a += a
            kept_b += b
            both += summary["tie"]
            neither += summary["neither"]
            judged += len(pairs)
            completed += 1
            per_video.append({"video": item["video_name"], "kept_a": a, "kept_b": b,
                              "judged": len(pairs), "unchanged": meta["unchanged"]})
    result = {"completed": completed, "videos": target["batch_size"]}
    if completed == target["batch_size"]:
        result.update(kept_a=kept_a, kept_b=kept_b, both=both, neither=neither, judged=judged,
                      net=kept_b-kept_a, per_video=per_video)
    return result
