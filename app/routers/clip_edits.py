"""Desktop source-video clipping and LosslessCut segment exchange."""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from app.config import get
from app.db import get_connection
from app.pipeline.clip_export import export_source_window
from app.services import clip_edits
from app.services.clip_previews import render_context_mp4
from app.task_engine.execution_models import ERROR_INVALID_ARGUMENT, ERROR_SOURCE_MISSING, ExecutionError
from app.ui.clip_editor_page import PAGE


router = APIRouter(tags=["clip-edits"])
API = "/api/clip-edits"


@contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    db = get_connection()
    try:
        clip_edits.ensure_schema(db)
        yield db
    except clip_edits.ClipEditError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    finally:
        db.close()


class OpenSource(BaseModel):
    candidate_id: str | None = Field(None, min_length=1, max_length=500)
    video_path: str | None = Field(None, min_length=1, max_length=32767)
    video_sha256: str | None = Field(None, pattern="^[0-9a-f]{64}$")


class SourcePath(BaseModel):
    video_path: str = Field(min_length=1, max_length=32767)


class Window(BaseModel):
    start_sec: float = Field(strict=True, allow_inf_nan=False, ge=0)
    end_sec: float = Field(strict=True, allow_inf_nan=False, gt=0)


class Segment(Window):
    label: str = Field("", max_length=500)
    edit_id: str | None = Field(None, pattern="^[0-9a-f]{32}$")
    revision: int | None = Field(None, strict=True, ge=1)
    candidate_id: str | None = Field(None, min_length=1, max_length=500)


class Export(Window):
    format: Literal["gif", "webp"]


class ImportSegments(BaseModel):
    csv_text: str = Field(max_length=4_000_000)


@router.get("/clip-editor", response_class=HTMLResponse)
def editor_page() -> str:
    return PAGE


@router.post(API + "/open")
def open_source(body: OpenSource) -> dict[str, Any]:
    with _database() as db:
        return clip_edits.open_source(db, **body.model_dump())


@router.get(API + "/sources/{source_id}")
def source_snapshot(source_id: str) -> dict[str, Any]:
    with _database() as db:
        return clip_edits.snapshot(db, source_id)


@router.post(API + "/sources/{source_id}/relink")
def relink(source_id: str, body: SourcePath) -> dict[str, Any]:
    with _database() as db:
        return clip_edits.relink(db, source_id, body.video_path)


@router.get(API + "/sources/{source_id}/media")
def media(source_id: str) -> FileResponse:
    with _database() as db:
        path, _ = clip_edits.source_file(db, source_id)
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


@router.get(API + "/sources/{source_id}/preview")
def preview(source_id: str, start_sec: float = Query(ge=0), end_sec: float = Query(gt=0)) -> FileResponse:
    with _database() as db:
        path, duration = clip_edits.source_file(db, source_id)
        start_sec, end_sec = clip_edits.validate_window(start_sec, end_sec, duration)
        try:
            output = render_context_mp4(path, start_sec, end_sec)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (RuntimeError, OSError) as exc:
            raise HTTPException(422, "无法生成兼容预览，请检查 FFmpeg 和原片") from exc
    return FileResponse(output, media_type="video/mp4", content_disposition_type="inline")


@router.post(API + "/sources/{source_id}/segments")
def save_segment(source_id: str, body: Segment) -> dict[str, Any]:
    with _database() as db:
        return clip_edits.save_segment(db, source_id, **body.model_dump())


@router.get(API + "/sources/{source_id}/segments.csv")
def download_csv(source_id: str) -> Response:
    with _database() as db:
        csv_text = clip_edits.export_csv(db, source_id)
    return Response(csv_text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="segments.csv"'})


@router.post(API + "/sources/{source_id}/import")
def import_segments(source_id: str, body: ImportSegments) -> dict[str, int]:
    with _database() as db:
        return clip_edits.import_csv(db, source_id, body.csv_text)


def _export_base() -> Path:
    return Path(get("paths.exports_dir", "data/exports")).resolve()


@router.post(API + "/sources/{source_id}/export")
def export_segment(source_id: str, body: Export) -> dict[str, Any]:
    with _database() as db:
        path, duration = clip_edits.source_file(db, source_id)
        start, end = clip_edits.validate_window(body.start_sec, body.end_sec, duration)
        try:
            result = export_source_window(path, start, end, body.format, None,
                                          cfg=get("adaptive", {}), output_base=_export_base())
        except ExecutionError as exc:
            status = 404 if exc.code == ERROR_SOURCE_MISSING else 422 if exc.code == ERROR_INVALID_ARGUMENT else 500
            raise HTTPException(status, exc.message) from exc
    return {**result, "download_url": API + "/exports/" + Path(result["file_path"]).name}


@router.get(API + "/exports/{filename}")
def download_export(filename: str) -> FileResponse:
    if not re.fullmatch(r"[0-9a-f]{64}\.(?:gif|webp)", filename):
        raise HTTPException(404, "导出文件不存在")
    path = _export_base() / "clips" / filename
    if path.resolve() != path or not path.is_file():
        raise HTTPException(404, "导出文件不存在")
    return FileResponse(path, filename=filename)
