"""Produce seekable browser previews of local source-video windows."""
from __future__ import annotations

import hashlib
import math
import os
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path

from app.services.source_identity import source_file_identity


_LOCKS = tuple(threading.Lock() for _ in range(32))


def render_context_mp4(source: Path, start_sec: float, end_sec: float, *,
                       cache_root: Path | None = None) -> Path:
    """Render a short window for browsers that cannot decode the original codec."""
    if not (math.isfinite(start_sec) and math.isfinite(end_sec) and start_sec >= 0
            and 0 < end_sec - start_sec <= 90.000001):
        raise ValueError("预览区间须大于零且不超过 90 秒")
    source = source.resolve(strict=True)
    file_identity = source_file_identity(source)
    identity = (str(source), file_identity, round(start_sec, 6), round(end_sec, 6))
    key = hashlib.sha256(repr(identity).encode("utf-8")).hexdigest()
    root = cache_root or Path(os.environ.get("GIFAGENT_PREVIEW_CACHE") or
                              Path(tempfile.gettempdir()) / "GifAgent" / "clip-previews")
    root.mkdir(parents=True, exist_ok=True)
    output = root / f"{key}.mp4"
    with _LOCKS[int(key[:2], 16) % len(_LOCKS)]:
        if source_file_identity(source) != file_identity:
            raise RuntimeError("原片在等待预览期间已更改，请重新打开")
        if output.is_file():
            return output
        temp = root / f".{key}-{uuid.uuid4().hex}.mp4"
        try:
            subprocess.run([
                os.environ.get("GIFAGENT_FFMPEG", "ffmpeg"), "-nostdin", "-v", "error",
                "-ss", f"{start_sec:.6f}", "-i", str(source), "-t", f"{end_sec-start_sec:.6f}",
                "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
                "-vf", "scale='max(2,trunc(min(960,iw)/2)*2)':-2", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(temp),
            ], check=True, timeout=180, capture_output=True)
            if source_file_identity(source) != file_identity:
                raise RuntimeError("原片在生成预览期间已更改，请重新打开")
            if temp.stat().st_size == 0:
                raise RuntimeError("FFmpeg 未生成视频预览")
            temp.replace(output)
        except subprocess.SubprocessError as exc:
            raise RuntimeError("FFmpeg 无法生成此处的原片预览") from exc
        finally:
            temp.unlink(missing_ok=True)
    # Only prune files made by this cache. A playing file may be locked on Windows.
    try:
        previews = sorted(root.glob("[0-9a-f]" * 64 + ".mp4"), key=lambda p: p.stat().st_mtime_ns)
        for old in previews[:-96]:
            if old != output:
                old.unlink(missing_ok=True)
    except OSError:
        pass
    return output
