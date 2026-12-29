"""Lighthouse worker invocation and timestamp selection."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Sequence, TypeVar

T = TypeVar("T")
DEFAULT_QUERY = "A visually interesting moment with a clear, complete action."


def _official_predictions(video: Path, query: str, duration: float, work: Path) -> list[dict[str, Any]]:
    home = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "GifAgent/lighthouse"
    runtime = "env-cu124" if os.getenv("LIGHTHOUSE_DEVICE", "cpu").strip().lower() == "cuda" else "env"
    python = Path(os.getenv("LIGHTHOUSE_PYTHON", str(home / runtime / "Scripts/python.exe")))
    ckpt = Path(os.getenv("LIGHTHOUSE_CHECKPOINT", str(home / "weights/clip_slowfast_cg_detr_qvhighlight.ckpt")))
    slowfast = Path(os.getenv("LIGHTHOUSE_SLOWFAST", str(home / "weights/SLOWFAST_8x8_R50.pkl")))
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    script = base / "scripts/lighthouse_worker.py"
    for path in (python, ckpt, slowfast, script):
        if not path.is_file():
            raise ValueError(f"Lighthouse 缺少 {path}，请参照 docs/lighthouse-ab.md 配置实验环境")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    with TemporaryDirectory(prefix="lighthouse-", dir=work) as scratch:
        output = Path(scratch) / "proposals.json"
        result = subprocess.run([
            str(python), str(script), "--video", str(video), "--duration", str(duration),
            "--query", query, "--checkpoint", str(ckpt), "--slowfast", str(slowfast),
            "--output", str(output),
        ], env=env, capture_output=True, timeout=max(300, math.ceil(duration * 12)))
        if result.returncode:
            message = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise RuntimeError("Lighthouse 推理失败：" + (message[-1] if message else str(result.returncode)))
        for line in result.stdout.splitlines():
            if line.startswith(b"Lighthouse cache "):
                print(line.decode("utf-8", errors="replace"), flush=True)
        proposals = json.loads(output.read_bytes())
    if not isinstance(proposals, list):
        raise ValueError("Lighthouse worker returned an invalid proposal list")
    return proposals


def _spread(values: Sequence[T], count: int) -> list[T]:
    if count <= 0:
        return []
    if count >= len(values):
        return list(values)
    if count == 1:
        return [values[len(values) // 2]]
    return [values[round(i * (len(values) - 1) / (count - 1))] for i in range(count)]


def _proposal_times(proposals: list[dict[str, Any]], duration: float, limit: int,
                    excluded_times: Sequence[float] = ()) -> list[float]:
    if limit <= 0:
        return []
    selected: list[tuple[float, float]] = []
    selected_times: list[float] = []
    valid = []
    for proposal in proposals:
        try:
            score, raw_start, raw_end = (float(proposal[k]) for k in ("score", "start_s", "end_s"))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(v) for v in (score, raw_start, raw_end)):
            continue
        start, end = max(0.0, raw_start), min(duration, raw_end)
        if end > start:
            valid.append((score, start, end))
    # Discard baseline collisions before NMS so a proposal that cannot be used
    # does not suppress a lower ranked, otherwise usable proposal.
    valid = [row for row in valid
             if not any(abs(round((row[1] + row[2]) / 2, 3) - t) <= 0.001 for t in excluded_times)]
    for _, start, end in sorted(valid, key=lambda row: -row[0]):
        point = round((start + end) / 2, 3)
        if point <= 0 or point >= duration or any(abs(point - t) <= 0.001 for t in selected_times):
            continue
        if any(
            max(0.0, min(end, r) - max(start, l)) >= 0.6 * (max(end, r) - min(start, l))
            for l, r in selected
        ):
            continue
        selected.append((start, end))
        selected_times.append(point)
        if len(selected) >= limit:
            break
    return selected_times


def _uniform_extras(duration: float, baseline: list[float], count: int) -> list[float]:
    chosen = list(baseline)
    extras: list[float] = []
    # Repeatedly bisect the largest remaining temporal gap, including video edges.
    while len(extras) < count:
        points = sorted([0.0, duration, *chosen])
        gaps = [(right - left, left, right) for left, right in zip(points, points[1:])]
        gaps = [g for g in gaps if g[0] > 0.002]
        if not gaps:
            break
        target = (len(extras) + 0.5) * duration / count
        _, left, right = max(gaps, key=lambda g: (g[0], -abs((g[1] + g[2]) / 2 - target), -g[1]))
        point = round((left + right) / 2, 3)
        if point <= 0 or point >= duration or any(abs(point - t) <= 0.001 for t in chosen):
            break
        chosen.append(point)
        extras.append(point)
    return sorted(extras)


def sample_lighthouse_union(
    video_path: str, duration: float, timed_grid: Sequence[float], work_dir: str,
) -> dict[str, list[float]]:
    """Plan the two production arms independently from a shared coarse grid."""
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Lighthouse sampling requires a positive video duration")
    # The production exporter requires at least two seconds even for guarded windows.
    if duration < 2.0:
        return {"A": [], "B": []}
    proposals = _official_predictions(Path(video_path), DEFAULT_QUERY, duration, Path(work_dir))
    return plan_lighthouse_union(duration, timed_grid, proposals)


def plan_lighthouse_union(
    duration: float, timed_grid: Sequence[float], proposals: list[dict[str, Any]], *, base_budget: int = 24,
) -> dict[str, list[float]]:
    """Plan both arms from one set of predictions, including a lab's fixed base budget."""
    baseline = _spread(timed_grid, base_budget) or [duration / 2]
    return {
        "A": sorted(baseline + _uniform_extras(duration, baseline, 6)),
        "B": sorted(baseline + _proposal_times(proposals, duration, 6, baseline)),
    }
