"""Stage 7: encode one ranked clip as a looping WebP."""
from __future__ import annotations

import hashlib
import os
from contextlib import AbstractContextManager, nullcontext

from app.pipeline.export_gif import (
    webp_window_command,
    _single_frame_cap,
)
from app.pipeline.export_source import VerifiedExportSource, inherited_export_source, probe_export_duration
from app.pipeline.quality_bridge import (
    _assert_quality_source_unchanged,
    _export_repair_recipe,
    _quality_config_from_pipeline_cfg,
    _quality_export_lineage,
)
from app.pipeline.ranking import FAVORITE_RANK_SCORE_FIELDS
from app.pipeline.stage_manifests import _make_artifact, _read_upstream_manifest, _save_manifest
from app.pipeline.timing import current_timings
from app.quality_moe.repair import build_ffmpeg_filter
from app.services.batch_logging import format_gif_export_line, run_webp_export_attempt
from app.services.gif_naming import assign_export_sequences, build_gif_filename
from app.services.gif_windows import resolve_export_window
from app.services.library_ingest import library_text_from_clip


def _stage_gif_clip(
    video_path: str,
    frames_dir: str,
    export_dir: str,
    work_dir: str,
    cfg: dict,
    clip_id: str | None = None,
    inputs: dict | None = None,
    *, verified_source: VerifiedExportSource | None = None,
) -> dict:
    """Read rank_dedup manifest, export exactly one animation for *clip_id*.

    Each gif_clip stage runs independently for a single clip.  Fails if
    *clip_id* is not found in the rank_dedup manifest.
    """
    source_context: AbstractContextManager[VerifiedExportSource | None] = (
        nullcontext(verified_source) if verified_source is not None else inherited_export_source(video_path)
    )
    with source_context as source:
        return _export_clip(video_path, export_dir, work_dir, cfg, clip_id, inputs, source)


def _export_clip(
    video_path: str, export_dir: str, work_dir: str, cfg: dict,
    clip_id: str | None, inputs: dict | None, source: VerifiedExportSource | None,
) -> dict:
    rank_manifest = _read_upstream_manifest(inputs or {}, "rank_dedup_manifest", "gif_clip")
    clips = rank_manifest.get("clips", [])

    GIF_MAX_WIDTH = cfg["gif_max_width"]
    MIN_DURATION = cfg["min_duration"]
    MAX_DURATION = cfg["max_duration"]
    quality_config = _quality_config_from_pipeline_cfg(cfg)

    target_clip = None
    for c in clips:
        if c.get("clip_id") == clip_id:
            target_clip = c
            break

    if target_clip is None:
        raise ValueError(f"clip_id {clip_id} not found in rank_dedup manifest")

    assessment = target_clip.get("quality_assessment")
    checked_digest = _assert_quality_source_unchanged(
        video_path, assessment, verified_sha256=source.sha256 if source else None,
    )
    total_duration = source.duration if source else probe_export_duration(video_path)
    if any("export_sequence" not in clip for clip in clips):
        # Historical rank manifests have no sequence. Derive it from the
        # complete selected set, never from stage completion/retry order.
        assign_export_sequences(
            clips,
            total_duration_s=total_duration,
            min_duration_s=MIN_DURATION,
            max_duration_s=MAX_DURATION,
            single_frame_max_duration_s=_single_frame_cap(cfg, MAX_DURATION),
        )
    # Guarded segments are already exact safe intervals.  Re-centering them
    # here could expand a split segment across its confirmed boundary.  Older
    # rank/dedup manifests have no such marker, so retain the shared bounded
    # window fallback for their legacy uncapped merged spans.
    window = resolve_export_window(
        target_clip,
        total_duration_s=total_duration,
        min_duration_s=MIN_DURATION,
        max_duration_s=MAX_DURATION,
        single_frame_max_duration_s=_single_frame_cap(cfg, MAX_DURATION),
    )
    start_ts = window.start_s
    end_ts = window.end_s
    duration = window.duration_s
    if target_clip.get("guarded_export_window"):
        if duration < 2.0 - 1e-6 or duration > 20.0 + 1e-6:
            raise ValueError(
                f"rank_dedup clip {clip_id} guarded action duration "
                f"{duration:.6f}s is outside [2.000000, 20.000000]"
            )
    if start_ts < 0 or end_ts > total_duration + 1e-6:
        raise ValueError(f"rank_dedup clip {clip_id} has an out-of-video window")
    if (
        not target_clip.get("guarded_export_window")
        and (
            duration < MIN_DURATION - 1e-6
            or duration > MAX_DURATION + 1e-6
        )
    ):
        raise ValueError(
            f"rank_dedup clip {clip_id} duration {duration:.6f}s is outside "
            f"[{MIN_DURATION:.6f}, {MAX_DURATION:.6f}]"
        )

    video_name = os.path.splitext(os.path.basename(video_path))[0]
    gif_name = build_gif_filename(
        video_name, target_clip["export_sequence"], start_ts, end_ts,
        sequence_width=len(str(len(clips))), extension="webp",
    )
    gif_path = os.path.join(export_dir, gif_name)

    print(f"  Exporting clip {clip_id}: {start_ts:.2f}s - {end_ts:.2f}s -> {gif_name}")

    repair_recipe = _export_repair_recipe(
        assessment,
        candidate_id=str(clip_id or ""),
        quality_config=quality_config,
    )
    ffmpeg_filter = build_ffmpeg_filter(
        repair_recipe, fps=None, max_width=GIF_MAX_WIDTH
    )
    command = webp_window_command(source.path if source else video_path, start_ts, end_ts, ffmpeg_filter)
    quality_lineage = _quality_export_lineage(
        assessment,
        candidate_id=str(clip_id or ""),
        video_path=video_path,
        start_ts=start_ts,
        end_ts=end_ts,
        config_hash=str(cfg["quality_moe_config_hash"]),
        repair_applied=repair_recipe is not None,
    )
    with current_timings().span("gif_export"):
        attempt = run_webp_export_attempt(command=command, output_path=gif_path)
    print(
        format_gif_export_line(
            video_name=video_name,
            index=int(target_clip.get("rank", 1)),
            total=len(clips),
            output_path=gif_path,
            status="OK" if attempt.success else "FAILED",
            worthiness=float(target_clip.get("gif_worthiness", 0.0)),
            duration_s=float(end_ts - start_ts),
            timestamp_s=float(start_ts),
            merged=int(target_clip.get("frame_count", 1)) > 1,
            frame_count=int(target_clip.get("frame_count", 1)),
            size_bytes=attempt.size_bytes,
            emotional_core=(target_clip.get("best_frame") or {}).get("emotional_core", "?"),
            error=attempt.error,
        ),
        flush=True,
    )

    if not attempt.success:
        raise RuntimeError(
            f"WebP export failed for clip {clip_id}: {gif_path}: {attempt.error}"
        )

    gif_sha256 = hashlib.sha256()
    with open(gif_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            gif_sha256.update(chunk)

    manifest = {
        "schema_version": (
            2 if rank_manifest.get("schema_version") == 2 else 1
        ),
        "stage": "gif_clip",
        "clip_id": clip_id,
        "gif_path": os.path.abspath(gif_path),
        "gif_name": gif_name,
        "rank": target_clip.get("rank", 1),
        "export_sequence": target_clip["export_sequence"],
        "sha256": gif_sha256.hexdigest(),
        "start_ts": start_ts,
        "end_ts": end_ts,
        "duration_s": duration,
        "size_bytes": int(attempt.size_bytes),
        "status": "succeeded",
        "output_key": f"gif_clip:{clip_id}",
        "quality_assessment": assessment,
        "library_text": library_text_from_clip(target_clip),
        **{field: target_clip[field] for field in FAVORITE_RANK_SCORE_FIELDS if field in target_clip},
        **quality_lineage,
    }
    if "favorite_ranking" in rank_manifest:
        manifest["favorite_ranking"] = rank_manifest["favorite_ranking"]
        manifest["final_score"] = target_clip["final_score"]
    if manifest["schema_version"] == 2:
        for field in (
            "action_boundary_mode",
            "action_start_ts",
            "action_peak_ts",
            "action_end_ts",
            "action_completeness_score",
            "action_boundary_confidence",
            "loop_quality_score",
            "action_split_reason",
            "action_split_index",
            "action_split_count",
            "action_vlm_verified",
            "action_fallback_reason",
            "action_analysis_version",
            "guarded_export_window",
            "transition_action",
            "transition_risk",
            "motion_type",
            "guard_reason",
            "analysis_record_id",
            "preexport_key",
            "source_feature_status",
        ):
            if field in target_clip:
                manifest[field] = target_clip[field]
    manifest_path = _save_manifest(work_dir, f"gif_clip_{clip_id}", manifest)

    return {
        "output_key": f"gif_clip:{clip_id}",
        "gif_path": os.path.abspath(gif_path),
        "sha256": gif_sha256.hexdigest(),
        "clip_id": clip_id,
        "export_source_identity": source.origin if source else "stage_local",
        "export_source_duration_probes": int(source is None or source.measured),
        "export_source_sha256_reads": int(
            source is not None and source.measured and source.sha256 is not None
            or checked_digest is not None and (source is None or source.sha256 is None)
        ),
        "_artifacts": [
            _make_artifact(gif_path, "gif_file", clip_id=clip_id),
            _make_artifact(manifest_path, "gif_clip_manifest", clip_id=clip_id),
        ],
    }
