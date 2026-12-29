from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.quality_lab.lighthouse_store import (
    InvalidSession,
    LighthouseStore,
    SessionNotFound,
    VoteConflict,
)

router = APIRouter(prefix="/api/lighthouse-ab", tags=["lighthouse-ab"])
_store: LighthouseStore | None = None
_store_lock = threading.Lock()


def _get_store() -> LighthouseStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = LighthouseStore()
        return _store


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SessionNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, VoteConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, InvalidSession):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail="Lighthouse operation failed")


class CreateSession(BaseModel):
    video_path: str = Field(min_length=1)
    query: str | None = Field(default=None, max_length=2000)
    budget: int = Field(ge=2, le=128)
    extra_budget: int = Field(default=6, ge=1, le=128)
    protocol: Literal["additive_v2", "moviepy_loop_v2"] = "additive_v2"
    baseline_session: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")


class Vote(BaseModel):
    mode: str
    pair_id: str
    choice: str


@router.post("/sessions")
def create_session(body: CreateSession) -> dict[str, str]:
    try:
        if body.protocol == "moviepy_loop_v2":
            return _get_store().create_session(body.video_path, None, body.budget, protocol=body.protocol,
                                               baseline_session=body.baseline_session)
        return _get_store().create_session(body.video_path, body.query, body.budget, body.extra_budget)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/sessions")
def list_sessions() -> list[dict[str, Any]]:
    try:
        return _get_store().list_sessions()
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/sessions/{session_id}")
def get_session(session_id: str, mode: str = Query("action", pattern="^(action|rank)$")) -> dict[str, Any]:
    try:
        return _get_store().get_session(session_id, mode)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/sessions/{session_id}/votes")
def post_vote(session_id: str, body: Vote) -> dict[str, Any]:
    try:
        return _get_store().vote(session_id, body.mode, body.pair_id, body.choice)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/sessions/{session_id}/favorite-ranking-result")
def favorite_ranking_result(session_id: str) -> dict[str, Any]:
    from app.quality_lab.favorite_ranking import batch_verdict
    try:
        return batch_verdict(_get_store(), session_id)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/sessions/{session_id}/local-motion-result")
def local_motion_result(session_id: str) -> dict[str, Any]:
    from app.quality_lab.local_motion import batch_result
    try:
        return batch_result(_get_store(), session_id)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/sessions/{session_id}/video/preview")
def get_preview(
    session_id: str,
    mode: str = Query(..., pattern="^(action|rank)$"),
    pair_id: str = Query(..., min_length=1, max_length=100),
    side: str = Query(..., pattern="^(left|right)$"),
) -> FileResponse:
    return _get_video(session_id, mode, pair_id, side, False)


@router.get("/sessions/{session_id}/video/context")
def get_context(
    session_id: str,
    mode: str = Query(..., pattern="^(action|rank)$"),
    pair_id: str = Query(..., min_length=1, max_length=100),
    side: str = Query(..., pattern="^(left|right)$"),
) -> FileResponse:
    return _get_video(session_id, mode, pair_id, side, True)


def _get_video(session_id: str, mode: str, pair_id: str, side: str, context: bool) -> FileResponse:
    try:
        path = _get_store().resolve_video(session_id, mode, pair_id, side, context)
        return FileResponse(
            path,
            media_type="video/mp4",
            filename=Path(path).name,
            content_disposition_type="inline",
            headers={"Cache-Control": "private, max-age=3600", "Accept-Ranges": "bytes"},
        )
    except Exception as exc:
        raise _http_error(exc) from exc
