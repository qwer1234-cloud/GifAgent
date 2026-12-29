"""Paired, local MoviePy loop endpoint experiment on a frozen candidate list."""
from pathlib import Path
import subprocess
from typing import Any

import numpy as np
from moviepy import ImageSequenceClip  # type: ignore[import-untyped]
from moviepy.video.tools.cuts import FramesMatches  # type: ignore[import-untyped]

from app.config import get
from app.pipeline.config import extract_config
from app.quality_lab.lighthouse_engine import _duration, _rank_windows, _score_locations
from app.services.action_boundary import ActionBoundaryConfig
from app.services.transition_guard import guard_candidate_window

FPS = 8
SIDE = 48
MAX_SHIFT = 1.0


def _match_endpoints(video: Path, start: float, end: float, safe_end: float,
                     policy: ActionBoundaryConfig) -> tuple[float, float] | None:
    left = max(0.0, start - MAX_SHIFT)
    right = min(safe_end, end + MAX_SHIFT)
    raw = subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", str(left), "-i", str(video),
        "-t", str(right - left), "-map", "0:v:0", "-an", "-vf",
        f"fps={FPS},scale={SIDE}:{SIDE}:flags=area", "-pix_fmt", "rgb24",
        "-f", "rawvideo", "pipe:1",
    ], check=True, capture_output=True, timeout=90).stdout
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, SIDE, SIDE, 3)
    if len(frames) < 2:
        return None
    # Score the original seam on the same sampled grid, with exclusive end.
    first = min(len(frames) - 1, round((start - left) * FPS))
    last = min(len(frames) - 1, max(first, round((end - left) * FPS) - 1))
    delta = frames[first].astype(float) - frames[last]
    threshold = float(np.sqrt(np.mean(delta ** 2))) - 1.0
    if threshold <= 0:
        return None
    with ImageSequenceClip(list(frames), fps=FPS) as clip:
        matches = FramesMatches.from_clip(clip, threshold, policy.max_duration_s, logger=None)
    for match in matches:
        a = left + match.start_time
        b = left + match.end_time + 1 / FPS
        if (0 <= a <= start and end <= b <= safe_end
                and abs(a - start) <= MAX_SHIFT and abs(b - end) <= MAX_SHIFT
                and policy.min_duration_s <= b - a <= policy.max_duration_s):
            return float(a), float(b)
    return None


def refine_frozen_windows(video: Path, original: list[dict[str, Any]], work: Path,
                          cfg: dict[str, Any], duration: float) -> list[dict[str, Any]]:
    """Recheck the short halo of each immutable A window, keeping all of A."""
    policy = ActionBoundaryConfig.from_mapping(cfg, strict=False)
    adjusted = []
    proxy = work / "loop-context.mkv"
    for window in original:
        start, end = window["start_s"], window["end_s"]
        left, right = max(0.0, start - MAX_SHIFT), min(duration, end + MAX_SHIFT)
        result = window
        if end - start < policy.max_duration_s and cfg.get("transition_guard_enabled"):
            # Small lossless proxy for the transition and seam checks only.
            subprocess.run([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-ss", str(left),
                "-i", str(video), "-t", str(right - left), "-map", "0:v:0", "-an",
                "-vf", f"fps={FPS},scale=320:-2:flags=area", "-c:v", "ffv1", str(proxy),
            ], check=True, capture_output=True, timeout=120)
            span = min(right - left, _duration(proxy) - 1 / FPS)
            a, b = start - left, end - left
            guard = guard_candidate_window(proxy, 0, span, (a + b) / 2, cfg)
            if (guard.transition_action == "keep" and not guard.guard_error
                    and not guard.hard_cut_count and not guard.soft_transition_count and b <= span):
                match = _match_endpoints(proxy, a, b, span, policy)
                if match is not None:
                    result = {**window, "start_s": left + match[0], "end_s": left + match[1]}
        adjusted.append(result)
    return adjusted


def generate_guarded_loops(video: Path, budget: int, work: Path,
                           frozen: tuple[list[dict[str, Any]], list[float]] | None = None
                           ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    snapshot = {"adaptive": get("adaptive", {}), "vlm": get("vlm", {})}
    cfg = extract_config(snapshot)
    duration = _duration(video)
    if frozen is None:
        times = [duration * (i + 0.5) / budget for i in range(budget)]
        scored = _score_locations(video, times, work, cfg, snapshot)
        original = _rank_windows(video, times, scored, duration, cfg)
    else:
        original, times = frozen
    return original, refine_frozen_windows(video, original, work, cfg, duration), {
        "baseline_times": times, "match_fps": FPS, "max_shift_s": MAX_SHIFT,
    }
