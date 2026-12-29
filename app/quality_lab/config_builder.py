"""Build frozen experiment configurations using the shared task rules."""
from __future__ import annotations

from typing import Any

# Keep the original entry points available to Quality Lab callers.
from app.task_engine.business_config import (
    compute_business_config_hash as compute_business_config_hash,
    deep_merge as deep_merge,
    normalize_task_config as normalize_task_config,
)
from app.task_engine.fingerprints import canonical_hash as canonical_hash


def build_task_config(
    *,
    base_config: dict[str, Any],
    experiment_overrides: dict[str, Any],
    video_paths: list[str],
    experiment_metadata: dict[str, Any],
) -> dict[str, Any]:
    """Build the final frozen task config for a Quality Lab experiment item.

    1. Deep-merge experiment overrides into the base config.
    2. Add video_paths and _experiment metadata.
    3. Compute a canonical config_hash from the business config (excluding
       runtime metadata like run_id, item_id, config_hash itself).
    4. Return the frozen config dict ready for use as a task job config_json.

    The config uses a flat pipeline structure at the top level (e.g.,
    ``adaptive``, ``vlm``, ``models``) — no ``config_snapshot`` nesting.
    """
    # Merge experiment overrides into the pipeline config.
    merged = deep_merge(base_config, experiment_overrides)

    # Add metadata.
    merged["video_paths"] = list(video_paths)
    merged["_experiment"] = dict(experiment_metadata)

    # Compute config_hash from business config only (exclude runtime metadata).
    merged["config_hash"] = compute_business_config_hash(merged)

    return merged
