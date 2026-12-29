"""Search a complete local video with one selected favorite animation."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Any

from app import db
from app.services.favorite_rank import VIDEO_SUFFIXES, _runtime
from app.services.source_identity import source_sha256 as source_sha256

Progress = Callable[[str, int, int], None]
MODEL = "Qwen3-VL-Embedding-2B"
_FAVORITES_SQL = """
    SELECT f.favorite_id, f.candidate_id, f.full_path, c.artifact_path,
           c.source_video_path, c.start_sec, c.end_sec
    FROM favorite_gifs f LEFT JOIN candidate_gifs c ON c.candidate_id = f.candidate_id
"""


def _favorites(where: str, arguments: tuple[str, ...], limit: int, offset: int) -> list[dict[str, Any]]:
    library = Path(os.getenv("GIFAGENT_LIBRARY_DB") or db.DB_PATH).expanduser().resolve()
    rows: list[dict[str, Any]] = []
    try:
        with closing(sqlite3.connect(library.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(_FAVORITES_SQL + where + " ORDER BY f.created_at DESC, f.favorite_id", arguments)
            for row in cursor:
                for raw in (row["full_path"], row["artifact_path"]):
                    if not raw:
                        continue
                    path = Path(raw)
                    if path.suffix.lower() not in {".gif", ".webp"}:
                        continue
                    try:
                        if not path.is_file() or not os.access(path, os.R_OK):
                            continue
                        path = path.resolve(strict=True)
                    except (OSError, RuntimeError):
                        continue
                    if offset:
                        offset -= 1
                    else:
                        rows.append({
                            "favorite_id": row["favorite_id"], "candidate_id": row["candidate_id"],
                            "name": path.name, "path": str(path), "available": True,
                            "source_video_path": row["source_video_path"], "start_sec": row["start_sec"],
                            "end_sec": row["end_sec"],
                        })
                    break
                if len(rows) == limit:
                    break
    except sqlite3.Error as exc:
        raise RuntimeError(f"无法读取收藏库 {library}（{exc}）") from exc
    return rows


def list_favorites(query: str = "", limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Page accessible GIF/WebP favorites in newest-first order."""
    if not 1 <= limit <= 200 or offset < 0:
        raise ValueError("每页可取 1 至 200 条收藏，起始位置必须大于等于 0")
    query = query.strip()
    if not query:
        return _favorites("", (), limit, offset)
    fields = ("f.favorite_id", "f.candidate_id", "f.full_path", "c.artifact_path", "c.source_video_path")
    where = " WHERE " + " OR ".join(f"instr(lower({field}), lower(?)) > 0" for field in fields)
    return _favorites(where, (query,) * len(fields), limit, offset)


def get_favorite(favorite_id: str) -> dict[str, Any]:
    rows = _favorites(" WHERE f.favorite_id = ?", (favorite_id,), 1, 0)
    if not rows:
        raise ValueError("所选收藏不存在，或该收藏的 GIF/WebP 文件无法读取")
    return rows[0]


def get_favorite_by_candidate(candidate_id: str) -> dict[str, Any]:
    rows = _favorites(" WHERE f.candidate_id = ?", (candidate_id,), 1, 0)
    if not rows:
        raise ValueError("这个候选未收藏，或其收藏 GIF/WebP 文件无法读取")
    return rows[0]


def _call_worker(payload: dict[str, Any], progress: Progress | None) -> dict[str, Any]:
    try:
        command, translate = _runtime("qwen_search_worker.py")
    except (ValueError, OSError) as exc:
        raise RuntimeError(f"找不到本地 Qwen 检索运行环境（{exc}）") from exc
    request_data = dict(payload)
    for key in ("video", "favorite_path", "cache"):
        request_data[key] = translate(payload[key])
    with TemporaryDirectory(prefix="gifagent-favorite-search-") as scratch:
        directory = Path(scratch)
        request = directory / "request.json"
        response = directory / "response.json"
        status = directory / "progress.json"
        log = directory / "worker.log"
        request.write_text(json.dumps(request_data), encoding="utf8")
        try:
            with log.open("wb") as output:
                proc = subprocess.Popen(
                    [*command, translate(request), translate(response)], stdout=output, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    # Deadline measures inactivity, so a feature-length or slowly indexed film can finish.
                    deadline = time.monotonic() + 900
                    last_stamp = -1
                    while proc.poll() is None:
                        try:
                            proc.wait(timeout=0.6)
                        except subprocess.TimeoutExpired:
                            pass
                        try:
                            stamp = status.stat().st_mtime_ns
                            if stamp != last_stamp:
                                update = json.loads(status.read_bytes())
                                if progress:
                                    progress(update["stage"], update["done"], update["total"])
                                last_stamp = stamp
                                deadline = time.monotonic() + 900
                        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                            pass
                        if time.monotonic() > deadline:
                            raise RuntimeError("本地 Qwen 检索进程连续 15 分钟没有进度，可以重试并复用已建索引")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
        except OSError as exc:
            raise RuntimeError(f"无法启动本地 Qwen 检索进程（{exc}）") from exc
        if proc.returncode or not response.is_file():
            error = response.with_suffix(".error")
            if error.is_file():
                reason = error.read_text(encoding="utf8")
            else:
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - 1500))
                    tail = stream.read()
                reason = tail.decode("utf-16-le" if b"\x00" in tail else "utf8", errors="replace")
            detail = " ".join(reason.strip("\ufeff").split())[-650:]
            raise RuntimeError(f"本地 Qwen 视觉检索失败，请检查模型环境及 FFmpeg（{detail or proc.returncode}）")
        result: dict[str, Any] = json.loads(response.read_bytes())
        return result


def search_favorite(
    favorite_id: str, video_path: str, *, top_k: int = 10, progress: Progress | None = None,
) -> dict[str, Any]:
    """Build/reuse a full-film visual index and return this favorite's highest cosine matches."""
    if not 1 <= top_k <= 50:
        raise ValueError("返回区间数必须在 1 至 50 之间")
    favorite = get_favorite(favorite_id)
    try:
        video = Path(video_path).expanduser().resolve(strict=True)
        if not video.is_file() or video.suffix.lower() not in VIDEO_SUFFIXES | {".mpg", ".mpeg", ".mts", ".m2ts", ".ts", ".flv"}:
            raise ValueError("请选择本地视频原片")
        stat = video.stat()
    except (OSError, RuntimeError) as exc:
        raise ValueError("无法读取指定的视频原片") from exc
    if progress:
        progress("prepare", 0, 0)
    video_digest = source_sha256(video)
    favorite_digest = source_sha256(favorite["path"])
    cache = Path(os.getenv("GIFAGENT_FAVORITE_SEARCH_CACHE") or Path(db.DB_PATH).resolve().parent / "favorite_search_cache")
    result = _call_worker({
        "video": str(video), "video_sha256": video_digest, "video_size": stat.st_size,
        "video_mtime_ns": stat.st_mtime_ns, "favorite_path": favorite["path"], "favorite_sha256": favorite_digest,
        "cache": str(cache.expanduser().resolve()), "top_k": top_k,
    }, progress)
    current = get_favorite(favorite_id)
    if (current["candidate_id"] != favorite["candidate_id"] or source_sha256(current["path"]) != favorite_digest
            or source_sha256(video) != video_digest):
        raise ValueError("原片或所选收藏已在检索期间更改，请重新检索")
    duration = float(result["duration_sec"])
    count = int(result["index_window_count"])
    matches = []
    for row in result["matches"]:
        start, end, score = float(row["start_sec"]), float(row["end_sec"]), float(row["score"])
        if not (0 <= start < end <= duration and -1 <= score <= 1):
            raise RuntimeError("Qwen 检索结果包含无效的窗口或相似度")
        matches.append({"start_sec": start, "end_sec": end, "score": score, "favorite_id": favorite_id,
                        "candidate_id": current["candidate_id"]})
    if not math.isfinite(duration) or not 0 < len(matches) <= min(top_k, count):
        raise RuntimeError("Qwen 检索未生成有效的全片索引或命中")
    if progress:
        progress("search", count, count)
    return {
        "model": MODEL, "favorite": {**current, "artifact_sha256": favorite_digest}, "video_path": str(video),
        "video_sha256": video_digest, "duration_sec": duration, "index_window_count": count,
        "index_version": result["index_version"], "index_cache_hit": result["index_cache_hit"], "matches": matches,
    }
