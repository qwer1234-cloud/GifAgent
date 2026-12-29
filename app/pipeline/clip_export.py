"""Export an explicitly requested window from a registered local source."""
from __future__ import annotations

import hashlib
import math
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from PIL import Image

from app.pipeline.export_gif import DEFAULT_WEBP_QUALITY, gif_window_commands, webp_window_command
from app.quality_moe.repair import build_ffmpeg_filter
from app.services.batch_logging import run_gif_export_attempt
from app.task_engine.execution_models import (
    ERROR_CONFIG_UNAVAILABLE, ERROR_INVALID_ARGUMENT, ERROR_RESULT_UNAVAILABLE,
    ERROR_SOURCE_MISSING, ExecutionError, ScopeSnapshot,
)


def export_clip(scope: ScopeSnapshot, video: str, start: float, end: float,
                file_format: str, quality: int | None) -> dict:
    relative = Path(video)
    if relative.anchor or ".." in relative.parts:
        raise ExecutionError(ERROR_INVALID_ARGUMENT, "use a registered scope-relative video path")
    source = Path(scope.directory) / relative
    if source not in map(Path, scope.video_paths) or source != source.resolve():
        raise ExecutionError(ERROR_INVALID_ARGUMENT, "video is not registered in this scope")
    cfg = scope.base_config["adaptive"]
    return export_source_window(source, start, end, file_format, quality, cfg=cfg,
                                output_base=scope.base_config.get("export_base_dir"),
                                max_duration=float(cfg.get("max_duration", 20)))


def export_source_window(source: Path, start: float, end: float, file_format: str,
                         quality: int | None, *, cfg: dict[str, Any],
                         output_base: str | Path | None, max_duration: float | None = None) -> dict:
    """Encode the exact window from a source already resolved by the calling workflow."""
    if not source.is_file():
        raise ExecutionError(ERROR_SOURCE_MISSING, "source video is unavailable")
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
        raise ExecutionError(ERROR_INVALID_ARGUMENT, "window must be positive")
    if max_duration is not None and end - start > max_duration:
        raise ExecutionError(ERROR_INVALID_ARGUMENT, f"window must be positive and at most {max_duration:g} seconds")
    if file_format not in ("gif", "webp") or (quality is not None and
            (file_format != "webp" or not 1 <= quality <= 100)):
        raise ExecutionError(ERROR_INVALID_ARGUMENT, "quality is supported only for WebP (1 to 100)")
    if not output_base:
        raise ExecutionError(ERROR_CONFIG_UNAVAILABLE, "scope has no configured export directory")
    root = Path(output_base).resolve() / "clips"
    if root.resolve() != root:
        raise ExecutionError(ERROR_CONFIG_UNAVAILABLE, "clip directory must be inside the export root")
    fps = cfg.get("gif_fps", 25) if file_format == "gif" else None
    video_filter = build_ffmpeg_filter(None, fps=fps,
                                       max_width=cfg.get("gif_max_width", 720))
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
             str(source)], check=True, capture_output=True, timeout=30,
        )
        if not end <= float(probe.stdout.strip()) + 1e-6:
            raise ExecutionError(ERROR_INVALID_ARGUMENT, "window exceeds source duration")
        root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=root) as tmp:
            output = Path(tmp) / f"clip.{file_format}"
            if file_format == "gif":
                palette = Path(tmp) / "palette.png"
                palette_cmd, gif_cmd = gif_window_commands(
                    str(source), start, end, video_filter, cfg, str(palette), str(output)
                )
                result = run_gif_export_attempt(palette_command=palette_cmd, gif_command=gif_cmd,
                                                palette_path=palette, output_path=output)
                if not result.success:
                    raise ExecutionError(ERROR_RESULT_UNAVAILABLE, result.error or "GIF export failed")
            else:
                quality = DEFAULT_WEBP_QUALITY if quality is None else quality
                command = webp_window_command(str(source), start, end, video_filter, quality)
                subprocess.run([*command, str(output)], check=True, capture_output=True, timeout=60)
            with Image.open(output) as animation:
                if animation.format != file_format.upper() or animation.n_frames < 2:
                    raise ExecutionError(ERROR_RESULT_UNAVAILABLE, "window produced fewer than two animation frames")
                frames = animation.n_frames
                animation.seek(frames - 1)
                animation.load()
            with output.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            final = root / f"{digest}.{file_format}"
            size = output.stat().st_size
            output.replace(final)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ExecutionError(ERROR_RESULT_UNAVAILABLE, "could not read or encode the requested clip") from exc
    return {"file_path": str(final), "format": file_format, "start_s": start, "end_s": end,
            "quality": quality, "frames": frames, "sha256": digest, "size_bytes": size}
