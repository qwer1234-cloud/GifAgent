"""Motion and editing measurements for the local agent memory cache.

Motion estimates describe the visible image, not tracked joints. Camera motion
is approximated by translation of textured points near the frame perimeter.
Cuts and loop quality are proxies at the supplied temporal resolution.
"""

from __future__ import annotations

import cv2
import numpy as np
from numpy.typing import NDArray

Pixels = NDArray[np.uint8]
Mask = NDArray[np.bool_]
Signal = NDArray[np.float64]

D_NAMES = (
    "motion_global_speed", "motion_speed", "motion_speed_p90", "motion_local_peak",
    "motion_active_area", "motion_center_share", "motion_rightward", "motion_downward",
    "motion_vertical_share", "motion_coherence", "motion_reversals",
    "motion_speed_cv", "motion_pulse", "motion_repetition",
)
E_NAMES = (
    "edit_duration_s", "edit_cut_count", "edit_middle_cut", "edit_max_jump",
    "edit_start_activity", "edit_end_activity", "edit_loop_gap", "edit_loop_excess",
)


def _jumps(gray: Pixels) -> tuple[Mask, NDArray[np.float32], float]:
    """Identify abrupt global changes using low-frequency luma and histogram gaps."""
    thumb = np.stack([cv2.resize(im, (24, 16), interpolation=cv2.INTER_AREA) for im in gray])
    thumb = thumb.astype(np.float32) / 255
    gap = np.abs(np.diff(thumb, axis=0)).mean(axis=(1, 2))
    hist = np.stack([cv2.calcHist([im], [0], None, [16], [0, 256])[:, 0] for im in gray])
    tv = np.abs(np.diff(hist, axis=0)).sum(axis=1) / (2 * gray.shape[1] * gray.shape[2])
    baseline = float(np.median(gap)) if len(gap) >= 3 else 0.0
    cuts = (gap > max(0.16, 3 * baseline)) | ((tv > 0.45) & (gap > 0.10))
    return cuts, gap, float(np.abs(thumb[0] - thumb[-1]).mean())


def _flows(gray: Pixels, cuts: Mask) -> tuple[NDArray[np.float32], NDArray[np.float32], Mask]:
    """Stride-three spatial summaries of dense flow; do not track across hard cuts."""
    n, h, w = gray.shape
    y, x = np.mgrid[1:h:3, 1:w:3].reshape(2, -1)
    radius = np.maximum(np.abs((x + 0.5) / w - 0.5), np.abs((y + 0.5) / h - 0.5))
    border = (radius >= 0.32) & (radius < 0.47)
    camera = np.zeros((n - 1, 2), dtype=np.float32)
    local = np.zeros((n - 1, x.size, 2), dtype=np.float32)
    flow = np.empty((h, w, 2), dtype=np.float32)
    for i in np.flatnonzero(~cuts):
        a, b = gray[i], gray[i + 1]
        if np.array_equal(a, b):
            continue
        field = cv2.calcOpticalFlowFarneback(a, b, flow, 0.5, 2, 13, 2, 5, 1.1, 0)[y, x]
        gx = cv2.Sobel(a, cv2.CV_16S, 1, 0)[y, x]
        gy = cv2.Sobel(a, cv2.CV_16S, 0, 1)[y, x]
        support = border & ((np.abs(gx) + np.abs(gy)) > 24)
        if support.sum() >= max(12, int(0.05 * border.sum())):
            camera[i] = np.median(field[support], axis=0)
        local[i] = field - camera[i]
    return camera, local, radius < 0.25


def _repetition(signal: Signal, valid: Mask) -> float:
    """Strongest positive autocorrelation after a trough, on a continuous shot."""
    # Use sample lag, not Hertz. A peak needs at least two observed cycles.
    runs = np.split(np.arange(len(valid)), np.flatnonzero(~valid) + 1)
    run = max((r[valid[r]] for r in runs), key=len)
    if len(run) < 6:
        return 0.0
    v = signal[run] - signal[run].mean(axis=0)
    energy = float(np.sum(v * v))
    if energy < 1e-8:
        return 0.0
    corr = np.array([np.sum(v[:-k] * v[k:]) / energy for k in range(1, len(v) // 2 + 1)])
    return float(corr[np.minimum.accumulate(corr) < 0].max(initial=0.0))


def _motion(gray: Pixels, dt: Signal, cuts: Mask) -> tuple[dict[str, float], Signal]:
    camera, local, center = _flows(gray, cuts)
    norm = np.hypot(*gray.shape[1:]) * dt
    # Ignore sub-pixel residuals from interpolation and compression.
    displacement = np.linalg.norm(local, axis=2)
    local[displacement < 0.3] = 0
    velocity = local / norm[:, None, None]
    magnitude = np.linalg.norm(velocity, axis=2)
    speed = magnitude.mean(axis=1)
    valid = ~cuts
    if not valid.any():
        return dict.fromkeys(D_NAMES, 0.0), speed
    weights = dt * valid
    weights /= weights.sum()
    mean_speed = float(weights @ speed)
    scale = mean_speed + 1e-8
    vec = velocity.mean(axis=1)
    signed = weights @ vec / scale
    aligned = np.linalg.norm(vec, axis=1)
    # Energy weighting prevents jitter at rest from looking like repeated reversals.
    dot = np.sum(vec[:-1] * vec[1:], axis=1)
    reversals = np.maximum(0, -dot).sum() / (aligned[:-1] @ aligned[1:] + 1e-10)
    pairs = valid[1:] & valid[:-1]
    pulse = np.abs(np.diff(speed))[pairs].mean() / scale if pairs.any() else 0.0
    values = (
        weights @ (np.linalg.norm(camera, axis=1) / norm),
        mean_speed,
        np.quantile(speed[valid], 0.9),
        weights @ np.quantile(magnitude, 0.95, axis=1),
        weights @ (magnitude > 0.02).mean(axis=1),
        weights @ magnitude[:, center].sum(axis=1) / (scale * magnitude.shape[1]),
        signed[0],
        signed[1],
        weights @ np.abs(velocity[:, :, 1]).mean(axis=1) / scale,
        weights @ aligned / scale,
        reversals,
        np.sqrt(weights @ ((speed - mean_speed) ** 2)) / scale,
        pulse,
        _repetition(np.column_stack((vec, speed)), valid),
    )
    return dict(zip(D_NAMES, map(float, values), strict=True)), speed


def extract_dynamics(
    frames: Pixels, times_s: Signal, duration_s: float,
) -> tuple[dict[str, float], dict[str, float]]:
    """Return motion and editing features in the cache schema order.

    Supply a non-empty uint8 grayscale or RGB stack in presentation order and
    actual frame times in seconds. Equal timestamps refer to one native frame.
    Speed units are frame diagonals per second. Coordinates increase right/down.
    """
    source = np.asarray(frames)
    times = np.asarray(times_s, dtype=np.float64)
    if source.dtype != np.uint8 or not (source.ndim == 3 or (source.ndim == 4 and source.shape[3] == 3)):
        raise ValueError("expected N×H×W grayscale or N×H×W×3 RGB uint8 frames")
    if not len(source) or min(source.shape[1:3]) < 4 or times.shape != (len(source),):
        raise ValueError("need one time per frame and dimensions of at least four pixels")
    if not np.isfinite(times).all() or (np.diff(times) < 0).any() or not 0 < duration_s < np.inf:
        raise ValueError("expected ordered finite frame times and positive duration")
    keep = np.r_[True, np.diff(times) > 0]
    times = times[keep]
    if len(times) == 1:
        edit = dict.fromkeys(E_NAMES, 0.0)
        edit["edit_duration_s"] = float(duration_s)
        return dict.fromkeys(D_NAMES, 0.0), edit
    gray = source[keep]
    if gray.ndim == 4:
        gray = np.stack([cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY) for frame in gray])
    cuts, gap, seam = _jumps(gray)
    motion, speed = _motion(gray, np.diff(times), cuts)
    midpoint = (times[1:] + times[:-1]) * 0.5 / duration_s
    edge = max(1, round(0.15 * len(speed)))
    base = motion["motion_speed"] + 0.001
    values = (
        duration_s, cuts.sum(), (cuts & (midpoint > 0.2) & (midpoint < 0.8)).any(),
        gap.max(), speed[:edge].mean() / base, speed[-edge:].mean() / base,
        seam, max(0.0, seam - float(np.median(gap))),
    )
    return motion, dict(zip(E_NAMES, map(float, values), strict=True))
