"""Map a selected video tree to its corresponding GIF export tree."""
from __future__ import annotations

from pathlib import Path


def video_export_directory(
    video_path: str | Path,
    export_base: str | Path,
    *,
    source_root: str | Path | None = None,
) -> Path:
    """Keep the selected root and relative parents, then the video stem.

    Standalone callers without a selected root retain ``base/video-stem``.
    Resolve input paths so traversal and symlinks cannot escape the root.
    """
    video = Path(video_path)
    base = Path(export_base)
    if source_root is None:
        return base / video.stem
    root = Path(source_root).resolve()
    try:
        relative = video.resolve().relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Video {video} is outside selected source root {root}") from exc
    return base / root.name / relative.parent / video.stem
