"""Standalone local comparison server, also mounted by the main desktop API."""
from fastapi import FastAPI

from app.routers.lighthouse_ab import router as experiment_router
from app.ui.lighthouse_ab_page import router as page_router

app = FastAPI(title="GifAgent 窗口盲评")
app.include_router(experiment_router)
app.include_router(page_router)
