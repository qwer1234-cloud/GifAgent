"""GIF export filename helpers with backwards-compatible parsing."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from app.services.gif_windows import resolve_export_window


_CONFLICT_SUFFIX = r"(?:\.[^.]+\.[0-9a-f]{12})?"
_MILLISECOND_FILENAME_RE = re.compile(
    r"@@@\d+_(?P<start>\d+)ms-(?P<end>\d+)ms" + _CONFLICT_SUFFIX + r"\.(?:gif|webp)$",
    re.IGNORECASE,
)
_SECOND_FILENAME_RE = re.compile(
    r"@@@\d+_(?P<start>\d+(?:\.\d+)?)s-(?P<end>\d+(?:\.\d+)?)s"
    + _CONFLICT_SUFFIX + r"\.(?:gif|webp)$",
    re.IGNORECASE,
)


def build_gif_filename(
    video_name: str, rank: int, start_sec: float, end_sec: float,
    *, sequence_width: int = 3, extension: Literal["gif", "webp"] = "gif",
) -> str:
    """Build a GIF name using a sequence and absolute video offsets in ms.

    The ``rank`` parameter name is retained for existing callers; new exports
    pass their chronological sequence and store score rank separately.
    """
    start_ms = int(round(float(start_sec) * 1000))
    end_ms = int(round(float(end_sec) * 1000))
    return f"{video_name}@@@{int(rank):0{max(3, sequence_width)}d}_{start_ms}ms-{end_ms}ms.{extension}"


def assign_export_sequences(
    clips: list[dict[str, Any]],
    *,
    total_duration_s: float,
    min_duration_s: float,
    max_duration_s: float,
    single_frame_max_duration_s: float | None = None,
) -> None:
    """Number selected clips by actual export time, retaining score order/rank."""
    def time_key(clip: dict[str, Any]) -> tuple[float, float, str]:
        window = resolve_export_window(
            clip,
            total_duration_s=total_duration_s,
            min_duration_s=min_duration_s,
            max_duration_s=max_duration_s,
            single_frame_max_duration_s=single_frame_max_duration_s,
        )
        return window.start_s, window.end_s, str(clip.get("clip_id") or "")

    for sequence, clip in enumerate(sorted(clips, key=time_key), start=1):
        clip["export_sequence"] = sequence


def parse_clip_filename(path: str | Path) -> tuple[float, float]:
    """Parse new millisecond names and legacy second names into seconds."""
    name = Path(path).name
    match = _MILLISECOND_FILENAME_RE.search(name)
    if match:
        return int(match.group("start")) / 1000.0, int(match.group("end")) / 1000.0
    match = _SECOND_FILENAME_RE.search(name)
    if match:
        return float(match.group("start")), float(match.group("end"))
    return 0.0, 0.0
