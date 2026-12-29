"""Local workbench entry points for finding windows from a single favorite."""

from __future__ import annotations

import copy
import io
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, Response
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services import favorite_search as engine
from app.services.clip_previews import render_context_mp4
from app.services.favorite_search_quality import check_favorite_search_hits

router = APIRouter(tags=["favorite-search"])
logger = logging.getLogger(__name__)

_API = "/api/favorite-search"
_PAGE = Path(__file__).resolve().parents[1] / "ui" / "static" / "favorite_search.html"
_jobs: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_picker_lock = threading.Lock()
# The index and quality model share the desktop's inference resources.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="favorite-search")
_ACTIVE = {"queued", "running"}
_MAX_JOBS = 64


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    favorite_id: str = Field(min_length=1, max_length=256)
    video_path: str = Field(min_length=1, max_length=32768)
    top_k: int = Field(default=10, ge=1, le=50)


class QualityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hit_ids: list[str] = Field(min_length=1, max_length=5)

    @field_validator("hit_ids")
    @classmethod
    def distinct_hits(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("每个命中只能选择一次。")
        return values


@router.get("/favorite-search", response_class=HTMLResponse)
def page() -> FileResponse:
    return FileResponse(_PAGE, media_type="text/html")


@router.post("/api/local-video/pick")
def pick_local_video(_: dict = Body(...)) -> dict[str, str | None]:
    import webview

    if not webview.windows:
        raise HTTPException(409, "当前没有 GifAgent 桌面窗口，请粘贴本机视频的完整路径。")
    if not _picker_lock.acquire(blocking=False):
        raise HTTPException(409, "桌面文件选择框已打开。")
    try:
        selected = webview.windows[0].create_file_dialog(
            webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=("视频文件 (*.mp4;*.mkv;*.mov;*.webm;*.avi;*.m4v;*.mpeg;*.mpg;*.wmv;*.ts;*.mts;*.m2ts;*.flv)",
                        "所有文件 (*.*)"),
        )
        return {"path": selected[0] if selected else None}
    except Exception as exc:
        logger.exception("Desktop file picker failed")
        raise HTTPException(503, "无法打开桌面文件选择框，请粘贴本机视频的完整路径。") from exc
    finally:
        _picker_lock.release()


@router.get(_API + "/favorites")
def favorites(q: str = Query("", max_length=300), limit: int = Query(12, ge=1, le=100),
              offset: int = Query(0, ge=0)) -> dict[str, Any]:
    try:
        rows = engine.list_favorites(query=q, limit=limit + 1, offset=offset)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"items": rows[:limit], "has_more": len(rows) > limit, "offset": offset}


@router.get(_API + "/favorites/by-candidate/{candidate_id}")
def favorite_by_candidate(candidate_id: str) -> dict[str, Any]:
    try:
        return engine.get_favorite_by_candidate(candidate_id)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(404, "当前候选尚未收藏或收藏文件已移走，请选择其他收藏。") from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get(_API + "/favorites/{favorite_id}")
def favorite_record(favorite_id: str) -> dict[str, Any]:
    try:
        return engine.get_favorite(favorite_id)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(404, "找不到这条收藏的本地文件，请选择其他收藏。") from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc)) from exc


def _favorite_path(favorite_id: str) -> Path:
    return Path(favorite_record(favorite_id)["path"])


@router.get(_API + "/favorites/{favorite_id}/preview")
def favorite_preview(favorite_id: str) -> FileResponse:
    path = _favorite_path(favorite_id)
    return FileResponse(path, media_type="image/webp" if path.suffix.lower() == ".webp" else "image/gif",
                        headers={"Cache-Control": "private, no-cache"})


@router.get(_API + "/favorites/{favorite_id}/thumbnail")
def favorite_thumbnail(favorite_id: str) -> Response:
    path = _favorite_path(favorite_id)
    try:
        with Image.open(path) as frame:
            frame.thumbnail((160, 90))
            data = io.BytesIO()
            frame.convert("RGB").save(data, format="JPEG", quality=75)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, "无法解码收藏的预览图。") from exc
    return Response(data.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, no-cache"})


def _get_job(job_id: str) -> dict[str, Any]:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "这次检索记录已过期，请重新检索。")
    return job


def _run_search(job: dict[str, Any]) -> None:
    def progress(stage: str, done: int, total: int) -> None:
        with _lock:
            job["progress"] = {"stage": stage, "done": done, "total": total}

    with _lock:
        job["status"] = "running"
    try:
        result = engine.search_favorite(job["favorite_id"], job["video_path"],
                                        top_k=job["top_k"], progress=progress)
        # IDs belong to this query. Other queries can return identical times.
        hits = [{**hit, "hit_id": uuid.uuid4().hex} for hit in result["matches"]]
        with _lock:
            job.update(status="ready", result={**result, "matches": hits})
    except Exception as exc:
        logger.exception("Favorite search %s failed", job["job_id"])
        with _lock:
            job.update(status="failed", error=str(exc) or type(exc).__name__)


@router.post(_API + "/jobs", status_code=202)
def start_search(body: SearchRequest) -> dict[str, Any]:
    try:
        video = Path(body.video_path.strip().strip('"')).expanduser().resolve(strict=True)
        if not video.is_file():
            raise ValueError
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(400, "找不到本地原片，请检查文件路径。") from exc
    request = {"favorite_id": body.favorite_id, "video_path": str(video), "top_k": body.top_k}
    with _lock:
        for job in _jobs.values():
            if job["status"] in _ACTIVE and all(job[k] == v for k, v in request.items()):
                return copy.deepcopy(job)
        if len(_jobs) >= _MAX_JOBS:
            expired = next((key for key, job in _jobs.items() if job["status"] not in _ACTIVE
                            and (job["quality"] or {}).get("status") not in _ACTIVE), None)
            if expired is None:
                raise HTTPException(429, "检索队列已满，请稍后再试。")
            del _jobs[expired]
        job_id = uuid.uuid4().hex
        job = dict(request, job_id=job_id, status="queued", error=None, result=None, quality=None,
                   progress={"stage": "prepare", "done": 0, "total": 0})
        _jobs[job_id] = job
        _executor.submit(_run_search, job)
        return copy.deepcopy(job)


@router.get(_API + "/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    with _lock:
        return copy.deepcopy(_get_job(job_id))


def _ready_result(job: dict[str, Any]) -> dict[str, Any]:
    if job["status"] != "ready":
        raise HTTPException(409, "请等待本次检索完成。")
    return job["result"]


def _resolve_hits(result: dict[str, Any], hit_ids: list[str]) -> list[dict[str, Any]]:
    known = {hit["hit_id"]: hit for hit in result["matches"]}
    try:
        return [known[key] for key in hit_ids]
    except KeyError as exc:
        raise HTTPException(404, "所选片段不属于本次检索。") from exc


def _verified_source(result: dict[str, Any]) -> Path:
    path = Path(result["video_path"])
    try:
        if engine.source_sha256(path) == result["video_sha256"]:
            return path
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("原片已移动或无法读取，请重新检索。") from exc
    raise ValueError("原片内容已变化，请重新检索。")


@router.get(_API + "/jobs/{job_id}/matches/{hit_id}/preview")
def match_preview(job_id: str, hit_id: str) -> FileResponse:
    with _lock:
        result = _ready_result(_get_job(job_id))
        hit, = _resolve_hits(result, [hit_id])
    try:
        path = _verified_source(result)
        preview = render_context_mp4(path, hit["start_sec"], hit["end_sec"])
        _verified_source(result)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return FileResponse(preview, media_type="video/mp4", headers={"Cache-Control": "private, no-cache"})


def _run_quality(result: dict[str, Any], hits: list[dict[str, Any]], quality: dict[str, Any]) -> None:
    with _lock:
        quality["status"] = "running"
    try:
        path = _verified_source(result)
        windows = [{"hit_id": h["hit_id"], "start_s": h["start_sec"], "end_s": h["end_sec"]} for h in hits]
        report = check_favorite_search_hits(path, windows, expected_sha256=result["video_sha256"])
        _verified_source(result)
        with _lock:
            quality.update(status="ready", report=report)
    except Exception as exc:
        logger.exception("Favorite match quality check failed")
        with _lock:
            quality.update(status="failed", error=str(exc) or type(exc).__name__)


@router.post(_API + "/jobs/{job_id}/quality", status_code=202)
def check_quality(job_id: str, body: QualityRequest) -> dict[str, Any]:
    with _lock:
        job = _get_job(job_id)
        result = _ready_result(job)
        hits = _resolve_hits(result, body.hit_ids)
        current = job["quality"]
        if current and current["status"] in _ACTIVE:
            if set(current["hit_ids"]) == set(body.hit_ids):
                return copy.deepcopy(job)
            raise HTTPException(409, "这次检索已有片段正在送检。")
        quality = {"status": "queued", "hit_ids": body.hit_ids, "error": None, "report": None}
        job["quality"] = quality
        _executor.submit(_run_quality, result, hits, quality)
        return copy.deepcopy(job)
