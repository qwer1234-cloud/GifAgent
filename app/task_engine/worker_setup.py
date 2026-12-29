"""Shared desktop and CLI worker configuration."""
from __future__ import annotations

from app.task_engine.adaptive_adapter import AdaptivePipelineAdapter
from app.task_engine.models import STAGE_ORDER, StageName
from app.task_engine.stages import StageAdapter


def build_adapters() -> dict[StageName, StageAdapter]:
    return {stage: AdaptivePipelineAdapter(stage) for stage in STAGE_ORDER}


def stage_worker_counts() -> tuple[int, int]:
    from app.config import load_config

    try:
        config = load_config() or {}
    except Exception:
        config = {}
    section = config.get("task_engine") or {}
    return (
        max(1, int(section.get("gpu_stage_workers", 1))),
        max(1, int(section.get("cpu_stage_workers", 1))),
    )
