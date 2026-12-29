"""Worker stage entry point, execution context and dispatch."""
from __future__ import annotations

import json
import os
import sys

from app.db import init_db
from app.pipeline.config import extract_config
# Preserve the historical imports used by scripts/test_video_adaptive.py.
from app.pipeline.stage_manifests import (
    _MANIFEST_NAME as _MANIFEST_NAME,
    _PREV_STAGE as _PREV_STAGE,
    _hash_artifact_id as _hash_artifact_id,
    _load_input_manifest as _load_input_manifest,
    _load_manifest as _load_manifest,
    _make_artifact as _make_artifact,
    _read_upstream_manifest as _read_upstream_manifest,
    _save_manifest as _save_manifest,
)
from app.pipeline.timing import reset_timings
from app.pipeline.vlm_runtime import _attach_live_vlm_base_url


class _TeeIO:
    """Write the same text to a log file and the original stream, flushing both."""

    def __init__(self, log_file, original):
        self._log = log_file
        self._original = original

    def write(self, data):
        self._log.write(data)
        self._log.flush()
        self._original.write(data)
        self._original.flush()

    def flush(self):
        self._log.flush()
        self._original.flush()

    def reconfigure(self, **kwargs):
        reconfigure = getattr(self._original, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(**kwargs)


def run_stage_mode(
    *,
    stage: str,
    video_path: str,
    work_dir: str,
    result_path: str,
    config_path: str,
    input_manifest_path: str | None = None,
    clip_id: str | None = None,
) -> None:
    """Run the adaptive pipeline in stage mode.

    Each stage reads its input manifest from the work directory (written
    by a previous stage), does only its own work, and writes its output
    manifest.  No stage re-executes work done by previous stages.

    Stage mode differs from direct mode:

    * Config is read from *config_path* (a JSON snapshot) instead of
      calling ``load_config()``.
    * Upstream inputs are read from *input_manifest_path* (a JSON file
      mapping artifact kinds to artifact metadata including file paths),
      NOT from directory guessing via ``prior_stage_work_dirs``.
    * All temporary files live under *work_dir*.
    * Export cleanup is **disabled** so previously-registered exports
      from earlier stages are never touched.
    * A machine-readable result JSON is written to *result_path*
      atomically (tmp + rename).
    * stdout/stderr are redirected to a log file under *work_dir*.
    """
    # Load config from the snapshot provided by the worker
    with open(config_path, "r", encoding="utf-8") as f:
        config_data = json.load(f)

    # Phase 3: Normalize config to unified top-level format.
    # Handles both historical config_snapshot wrapper and new flat format.
    from app.task_engine.business_config import normalize_task_config
    config_data = normalize_task_config(config_data)

    # Override the global config module so that ``get()`` calls inside
    # helpers (via imported modules) see the correct values.  Restore in
    # finally covering init_db / extract_config / log setup, not only the
    # stage body — otherwise a failure before the inner try leaks the job
    # snapshot into the rest of the process.
    from app.config import swap_config_override

    previous_config = swap_config_override(config_data)
    log_file = None
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    redirected = False
    timings = reset_timings()
    try:
        init_db()

        video_name = os.path.splitext(os.path.basename(video_path))[0]
        FRAMES_DIR = os.path.join(work_dir, "frames")
        EXPORT_DIR = os.path.join(work_dir, "exports", video_name)
        os.makedirs(FRAMES_DIR, exist_ok=True)
        os.makedirs(EXPORT_DIR, exist_ok=True)

        cfg = extract_config(config_data)
        # Stage mode never cleans the export dir
        cfg["clear_output_dir"] = False

        # P0-2: Load input manifest from the path the adapter provides.
        # This replaces the old prior_stage_work_dirs directory guessing.
        input_manifest: dict = {}
        if input_manifest_path and os.path.exists(input_manifest_path):
            with open(input_manifest_path, "r", encoding="utf-8") as f:
                input_manifest = json.load(f)

        # Redirect prints to a line-buffered log and keep the console copy.
        log_path = os.path.join(work_dir, "stage.log")
        log_file = open(log_path, "w", encoding="utf-8", buffering=1)
        sys.stdout = _TeeIO(log_file, old_stdout)
        sys.stderr = _TeeIO(log_file, old_stderr)
        redirected = True

        live = _attach_live_vlm_base_url(cfg, config_data)
        if live:
            print(f"  [stage runtime] vlm_base_url={live}", flush=True)
        with timings.span("stage"):
            output = _run_stage(
                stage,
                video_path=video_path,
                frames_dir=FRAMES_DIR,
                export_dir=EXPORT_DIR,
                work_dir=work_dir,
                cfg=cfg,
                input_manifest=input_manifest,
                clip_id=clip_id,
                config_data=config_data,
            )
    finally:
        if redirected:
            sys.stdout.flush()
            sys.stderr.flush()
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        if log_file is not None:
            log_file.close()
        swap_config_override(previous_config)

    # Build artifact list from the stage handler's explicit output.
    # Phase 2: Each stage handler explicitly returns artifacts with
    # artifact_kind.  We no longer scan directories by extension.
    artifacts: list[dict] = list(output.get("_artifacts", []))

    # Extract scalar metrics from the pipeline output
    metrics: dict[str, int | float | str] = {}
    for k, v in output.items():
        if isinstance(v, (int, float, str)):
            metrics[k] = v

    result = {
        "stage": stage,
        "output_key": output.get("output_key", stage),
        # P0-2: propagate the explicit terminal outcome so the worker can
        # mark materialize needs_attention on unrecoverable publish conflicts.
        "outcome": output.get("outcome", "succeeded"),
        "artifacts": artifacts,
        "metrics": metrics,
    }
    timing_payload = timings.to_dict()
    if timing_payload:
        result["timings"] = timing_payload

    # Write atomically
    tmp_path = result_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, result_path)


def _run_stage(
    stage: str,
    *,
    video_path: str,
    frames_dir: str,
    export_dir: str,
    work_dir: str,
    cfg: dict,
    input_manifest: dict | None = None,
    clip_id: str | None = None,
    config_data: dict | None = None,
) -> dict:
    """Dispatch to the correct per-stage handler.

    Each handler reads its input from the upstream artifact paths
    provided in *input_manifest* (P0-2), NOT from directory guessing
    via ``prior_stage_work_dirs``.

    Stage modules are imported here (not at module level) because they
    import the manifest helpers below; this keeps ``stage_io`` importable
    without the full stage closure.
    """
    inputs = input_manifest or {}
    if stage == "discover":
        from app.pipeline.stages.discover import _stage_discover

        return _stage_discover(video_path, work_dir, cfg)
    elif stage == "sample":
        from app.pipeline.stages.sample import _stage_sample

        return _stage_sample(video_path, frames_dir, work_dir, cfg, inputs, config_data)
    elif stage == "vlm":
        from app.pipeline.stages.vlm import _stage_vlm

        return _stage_vlm(frames_dir, work_dir, cfg, inputs, config_data)
    elif stage == "refine":
        from app.pipeline.stages.refine import _stage_refine

        return _stage_refine(video_path, frames_dir, work_dir, cfg, inputs, config_data)
    elif stage == "synthesize":
        from app.pipeline.stages.synthesize import _stage_synthesize

        return _stage_synthesize(work_dir, cfg, inputs)
    elif stage == "rank_dedup":
        from app.pipeline.stages.rank_dedup import _stage_rank_dedup

        return _stage_rank_dedup(
            video_path, export_dir, work_dir, cfg, inputs, config_data
        )
    elif stage == "gif_clip":
        from app.pipeline.stages.gif_clip import _stage_gif_clip

        return _stage_gif_clip(video_path, frames_dir, export_dir, work_dir, cfg, clip_id, inputs)
    elif stage == "materialize":
        from app.pipeline.stages.materialize import _stage_materialize

        return _stage_materialize(video_path, export_dir, work_dir, cfg, inputs, config_data)
    else:
        raise ValueError(f"Unknown stage: {stage}")
