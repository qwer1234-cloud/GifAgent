"""Assemble the FastAPI application and initialize the standalone runtime."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db import init_db
from app.config import load_config
from app.routers.candidates import router as candidates_router
from app.routers.clip_edits import router as clip_edits_router
from app.routers.favorite_search import router as favorite_search_router
from app.routers.preference import router as preference_router
from app.routers.tasks import router as tasks_router
from app.routers.quality_lab import router as quality_lab_router
from app.routers.lighthouse_ab import router as lighthouse_ab_router
from app.ui.lighthouse_ab_page import router as lighthouse_page_router
from app.routers.workbench import router as workbench_router
from app.routers.media import router as media_router

# Existing Python callers can keep importing the original endpoint names.
from app.routers.media import (
    _bg_processing as _bg_processing,
    _scheduler as _scheduler,
    api_build_index as api_build_index,
    api_get_media as api_get_media,
    api_get_media_with_review as api_get_media_with_review,
    api_preprocess as api_preprocess,
    api_process_frames as api_process_frames,
    api_progress as api_progress,
    api_review_next as api_review_next,
    api_save_feedback as api_save_feedback,
    api_scan as api_scan,
    api_score_all as api_score_all,
    api_score_media as api_score_media,
    status as status,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_config()
    # Workbench routes can query candidates before the first preference request.
    init_db(apply_preference=True)
    yield


app = FastAPI(title="GifAgent", lifespan=lifespan)
app.include_router(candidates_router)
app.include_router(clip_edits_router)
app.include_router(favorite_search_router)
app.include_router(preference_router)
app.include_router(tasks_router)
app.include_router(quality_lab_router)
app.include_router(lighthouse_ab_router)
app.include_router(lighthouse_page_router)
app.include_router(workbench_router)
app.include_router(media_router)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
