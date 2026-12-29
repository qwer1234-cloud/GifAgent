"""Shared submission configuration preparation (framework-agnostic).

Single implementation of the deep-merge → video_paths/_task → normalize →
action hash → business hash → endpoint-freeze pipeline used by the HTTP
router, the task tools and Quality Lab.  The repository never performs
endpoint resolution inside its write transaction; ``prepare_job`` freezes
runtime endpoints strictly outside it while preserving the caller's
business config and hashes.
"""

from __future__ import annotations

import json
from typing import Any

from app.quality_moe.config import freeze_quality_runtime_config
from app.task_engine.execution_models import (
    ERROR_INVALID_ARGUMENT,
    ExecutionError,
    PreparedJob,
)
from app.task_engine.models import CreateJob


def build_business_config(
    base_config: dict[str, Any],
    overrides: dict[str, Any] | None,
    *,
    video_paths: list[str] | None,
    limit: int,
    extensions: str,
) -> dict[str, Any]:
    """Deep-merge overrides into the base config and freeze the hashes.

    Preserves the legacy hash semantics: ``action_config_hash`` over the
    adaptive subset, then ``config_hash`` over the business config (all
    non-underscore top-level keys except ``config_hash`` itself, so
    ``task_work_dir``/``export_base_dir`` participate).
    """
    from app.pipeline.config import (
        DEFAULT_SAMPLING_MODE,
        normalize_ranking_mode,
        normalize_sampling_mode,
    )
    from app.task_engine.business_config import (
        compute_business_config_hash,
        deep_merge,
        normalize_task_config,
    )
    from app.services.action_config import freeze_action_config

    merged = deep_merge(base_config, overrides or {})
    merged["video_paths"] = list(video_paths or [])
    merged["_task"] = {"limit": limit, "extensions": extensions}

    normalized = normalize_task_config(merged)
    adaptive = normalized.setdefault("adaptive", {})
    if not isinstance(adaptive, dict):
        raise ExecutionError(ERROR_INVALID_ARGUMENT, "adaptive must be an object")
    try:
        adaptive["sampling_mode"] = normalize_sampling_mode(adaptive.get("sampling_mode", DEFAULT_SAMPLING_MODE))
        adaptive["ranking_mode"] = normalize_ranking_mode(adaptive.get("ranking_mode"))
    except ValueError as exc:
        raise ExecutionError(ERROR_INVALID_ARGUMENT, str(exc)) from exc
    _, action_config_hash = freeze_action_config(adaptive)
    normalized["action_config_hash"] = action_config_hash
    # Recompute the business hash from the FINAL merged config; never
    # trust a config_hash carried in the overrides.
    normalized["config_hash"] = compute_business_config_hash(normalized)
    return normalized


def prepare_job(command: CreateJob) -> PreparedJob:
    """Freeze runtime endpoints for a job command (outside transactions).

    Keeps the business config and ``config_hash`` computed by the caller;
    only auto-resolved runtime endpoints are materialized into the stored
    snapshot, matching the legacy ``create_job`` behavior.
    """
    config: dict[str, Any] = (
        json.loads(command.config_json) if command.config_json else {}
    )
    frozen = freeze_quality_runtime_config(config)
    frozen_config_json = json.dumps(
        frozen, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    config_hash = str(frozen.get("config_hash") or "")
    frozen_command = CreateJob(
        directory=command.directory,
        config_json=frozen_config_json,
        limit=command.limit,
        extensions=command.extensions,
    )
    return PreparedJob(command=frozen_command, config_hash=config_hash)
