"""Stage 6: rank_dedup -- guard, dedup, quality boundary, ranking."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from app.pipeline.dedup_trace import DedupTrace
from app.pipeline.export_gif import _apply_boundary_snaps, _single_frame_cap, _temporal_media_duration
from app.pipeline.prompts import _scoring_vlm_options, _vlm_options, get_score_prompt
from app.pipeline.quality_bridge import (
    _evaluate_quality_pipeline_candidates,
    _quality_moe_summary,
)
from app.pipeline.ranking import (
    _clip_base_export_payload,
    _assign_candidate_identities,
    _compute_clip_embeddings,
    _planned_output_count,
    _rank_pipeline_clips,
)
from app.pipeline.scoring import _resolve_score_calibrator, _score_vlm_frame
from app.pipeline.stage_manifests import (
    _hash_artifact_id,
    _make_artifact,
    _read_upstream_manifest,
    _save_manifest,
)
from app.pipeline.timing import current_timings
from app.pipeline.vlm_runtime import (
    OLLAMA_BASE,
    _attach_live_vlm_base_url,
    _materialize_vlm_runtime,
    _resolve_vlm_runtime,
    _validate_vlm_provider,
)
from app.services.action_boundary import ActionBoundaryConfig
from app.services.action_config import freeze_action_config
from app.services.action_pipeline import materialize_action_candidates
from app.services.clip_dedup import embedding_dedup_clips, temporal_dedup_clips
from app.services.frame_extract import extract_frames
from app.services.gif_naming import assign_export_sequences
from app.services.gif_windows import resolve_export_window
from app.services.temporal_evidence import TemporalEvidenceCache

if TYPE_CHECKING:
    import sqlite3

    from app.services.candidate_capture import CaptureBatchResult, PersistedCapture
    from app.services.curve_source_features import CurveFeatureResult, CurveWindow

JsonObject = dict[str, Any]


# ── Task 3: candidate capture integration (single shared integration point) ─


@dataclass
class RankCaptureContext:
    """Everything the shared rank stage needs to capture candidate evidence.

    ``source_sha256`` is resolved lazily during capture when the config did
    not pin it, so the context itself stays mutable.
    """

    enabled: bool
    mode: str
    run_id: str
    video_path: str
    source_sha256: str
    capture_version: str
    evidence_root: Path
    db_path: str | None
    runtime: object | None
    failure_policy: str


def _rank_capture_context(
    video_path: str, cfg: JsonObject, stage_id: str = "standalone-rank-stage"
) -> RankCaptureContext:
    """Build the capture context from the frozen flat pipeline config.

    Disabled by default: when ``candidate_capture_enabled`` is false the
    capture path must not touch the database or the feature runtime at all.
    """
    enabled = bool(cfg.get("candidate_capture_enabled", False))
    mode = str(cfg.get("curve_preference_mode") or "off").lower()
    if mode in ("", "disabled"):
        mode = "off"
    runtime = cfg.get("curve_source_runtime")
    if runtime is None and enabled:
        from app.services.curve_source_runtime import CurveSourceRuntime

        runtime = CurveSourceRuntime(owner=f"rank:{os.path.basename(video_path)}")
    # A task's stage id survives retries, but a new job gets new evidence.
    # Legacy direct callers have no task id and retain their path-based key.
    run_key = os.path.abspath(video_path)
    if stage_id not in {"direct", "standalone-rank-stage"}:
        run_key += "\0" + stage_id
    return RankCaptureContext(
        enabled=enabled,
        mode=mode,
        run_id=f"rank-{hashlib.sha256(run_key.encode('utf-8')).hexdigest()[:16]}",
        video_path=video_path,
        source_sha256=str(cfg.get("source_video_sha256") or ""),
        capture_version=str(cfg.get("candidate_capture_version", "capture-v1")),
        evidence_root=Path(
            cfg.get("candidate_capture_evidence_root", "data/candidate_evidence")
        ),
        db_path=str(cfg.get("candidate_capture_db_path") or "") or None,
        runtime=runtime,
        failure_policy=str(cfg.get("candidate_capture_failure_policy", "record_and_retry")),
    )


def _open_capture_connection(context: RankCaptureContext) -> sqlite3.Connection:
    if context.db_path:
        import sqlite3

        conn = sqlite3.connect(context.db_path, timeout=30)
    else:
        from app.db import get_connection

        conn = get_connection()
    conn.row_factory = None
    return conn


def _clip_feature_windows(clips: list[JsonObject]) -> list[tuple[JsonObject, "CurveWindow"]]:
    from app.services.curve_source_features import CurveWindow

    windows: list[tuple[JsonObject, CurveWindow]] = []
    for clip in clips:
        key = clip.get("preexport_key")
        start_us = clip.get("start_us")
        end_us = clip.get("end_us")
        if not key or not isinstance(start_us, int) or not isinstance(end_us, int):
            continue
        windows.append(
            (
                clip,
                CurveWindow(
                    preexport_key=key, start_us=start_us, end_us=end_us
                ),
            )
        )
    return windows


def _extract_features_for_clips(
    context: RankCaptureContext, clips: list[JsonObject]
) -> dict[str, "CurveFeatureResult"]:
    """Extract source curve features for all post-dedup windows in one batch
    request per video; results are keyed strictly by preexport key."""
    from app.services.curve_source_features import CurveFeatureResult
    from app.services.curve_source_runtime import CurveSourceRuntime

    window_pairs = _clip_feature_windows(clips)
    if not window_pairs:
        return {}
    if not isinstance(context.runtime, CurveSourceRuntime):
        # A fake/test runtime only needs the evaluate_video protocol.
        if context.runtime is None or not hasattr(context.runtime, "evaluate_video"):
            return {}
    windows = tuple(window for _clip, window in window_pairs)
    try:
        results = context.runtime.evaluate_video(
            Path(context.video_path),
            context.source_sha256,
            windows,
            float(120.0),
        )
    except Exception:
        return {
            window.preexport_key: CurveFeatureResult(
                preexport_key=window.preexport_key,
                status="UNAVAILABLE",
                feature_version="curve-source-v1",
                extractor_sha256="",
                features=None,
                actual_timestamps=(),
                input_hash="",
                missing_reasons=("inference_runtime_unavailable",),
                wall_clock_ms=0.0,
            )
            for _clip, window in window_pairs
        }
    by_key: dict[str, CurveFeatureResult] = {}
    for result in results:
        by_key[result.preexport_key] = result
    return by_key


def _resolve_capture_source_sha(
    context: RankCaptureContext,
    clips: list[JsonObject],
) -> str:
    """Resolve the REAL source video SHA-256 before any feature extraction.

    Prefers the identity already frozen onto the clips by
    ``assign_candidate_capture_identities`` (every clip carries the same
    hash); falls back to hashing the file. Feature extraction without a
    verified source identity is refused.
    """
    if context.source_sha256:
        return context.source_sha256
    clip_shas = {
        str(clip["source_video_sha256"])
        for clip in clips
        if clip.get("source_video_sha256")
    }
    if len(clip_shas) == 1:
        context.source_sha256 = next(iter(clip_shas))
        return context.source_sha256
    from app.services.candidate_capture import compute_source_sha256

    context.source_sha256 = compute_source_sha256(context.video_path)
    return context.source_sha256


def mount_source_features(
    context: RankCaptureContext,
    clips: list[JsonObject],
) -> dict[str, "CurveFeatureResult"]:
    """Extract source curve features once per video and mount them onto the
    clips BEFORE the shared scoring runs, so curve probability (and therefore
    nominal/effective) is computed from THIS run's features bound to the
    real source hash.

    Returns the per-preexport-key results; mounting is a no-op when capture
    is disabled, and yields no features when the source identity cannot be
    verified.
    """
    if not context.enabled or not clips:
        return {}
    try:
        _resolve_capture_source_sha(context, clips)
    except Exception as exc:
        print(f"  Candidate capture: source identity unavailable ({exc})")
        return {}
    results = _extract_features_for_clips(context, clips)
    for clip in clips:
        key = clip.get("preexport_key")
        if not key:
            continue
        feature = results.get(key)
        if feature is None:
            continue
        clip["_source_feature_evidence"] = feature
        clip["source_feature_status"] = feature.status
        clip["source_feature_version"] = feature.feature_version
        if feature.status == "AVAILABLE":
            if feature.features is None:
                raise ValueError("Available source feature is missing its values")
            clip["source_features"] = dict(feature.features)
    return results


def _restore_capture_timing(conn: sqlite3.Connection, payload: JsonObject) -> bool:
    """A retry records the first extraction duration, never a new measurement.

    Only the original, checksum-verified duration can be reused. The caller
    still performs the full immutable payload comparison on the second write.
    """
    feature = payload.get("source_feature")
    if not isinstance(feature, dict):
        return False
    row = conn.execute(
        "SELECT payload_path, payload_sha256 FROM candidate_analysis_records "
        "WHERE run_id=? AND preexport_key=? AND capture_version=? AND capture_status='CAPTURED'",
        (payload["run_id"], payload["preexport_key"], payload["capture_version"]),
    ).fetchone()
    if row is None:
        return False
    original = Path(row[0]).read_bytes()
    if hashlib.sha256(original).hexdigest() != row[1]:
        return False
    previous = json.loads(original).get("source_feature")
    if not isinstance(previous, dict) or "wall_clock_ms" not in previous:
        return False
    feature["wall_clock_ms"] = previous["wall_clock_ms"]
    return True


def capture_rank_candidates(
    context: RankCaptureContext,
    clips: list[JsonObject],
    runtime_snapshot: JsonObject | None = None,
) -> "CaptureBatchResult":
    """Persist every post-dedup scorable candidate after the Quality MoE gate
    AND after the shared ranking froze the exact three-way scores.

    Feature extraction already happened in :func:`mount_source_features`
    before ranking; this only persists. Failures are recorded as versioned
    failure payloads and returned in ``failed_preexport_keys``; they never
    raise into the ranking path.
    """
    from app.services.candidate_capture import (
        CaptureBatchResult,
        CaptureConflict,
        persist_capture,
    )
    from app.services.preference_schema import apply_preference_schema

    if not context.enabled or not clips:
        return CaptureBatchResult(captures=(), failed_preexport_keys=())

    captures: list[PersistedCapture] = []
    failed_keys: list[str] = []
    for clip in clips:
        clip.pop("analysis_record_id", None)
        clip.pop("capture_failed_reason", None)
        clip["capture_status"] = "FAILED"
    conn = _open_capture_connection(context)
    try:
        apply_preference_schema(conn)
        evidence_root = Path(context.evidence_root)
        evidence_root.mkdir(parents=True, exist_ok=True)

        if not context.source_sha256:
            from app.services.candidate_capture import compute_source_sha256

            try:
                context.source_sha256 = compute_source_sha256(context.video_path)
            except Exception as exc:
                print(f"  Candidate capture: source identity unavailable ({exc})")
                return CaptureBatchResult(captures=(), failed_preexport_keys=())

        for clip in clips:
            key = clip.get("preexport_key")
            if not key:
                continue
            # Feature evidence was mounted BEFORE the shared ranking
            # (mount_source_features); capture only freezes what scoring used.
            feature = clip.pop("_source_feature_evidence", None)
            payload = _capture_payload_for_clip(
                context, clip, feature, runtime_snapshot
            )
            try:
                try:
                    persisted = persist_capture(conn, payload, evidence_root)
                except CaptureConflict:
                    if not _restore_capture_timing(conn, payload):
                        raise
                    persisted = persist_capture(conn, payload, evidence_root)
                if persisted.capture_status != "CAPTURED":
                    failed_keys.append(str(key))
                    clip["capture_status"] = persisted.capture_status
                    continue
                captures.append(persisted)
                clip["analysis_record_id"] = persisted.record_id
                clip["capture_status"] = "CAPTURED"
            except Exception as exc:
                failed_keys.append(str(key))
                clip["capture_status"] = "FAILED"
                clip["capture_failed_reason"] = str(exc)[:200]
                _persist_capture_failure(conn, context, clip, payload, exc)
        conn.commit()
    finally:
        conn.close()
    return CaptureBatchResult(
        captures=tuple(captures), failed_preexport_keys=tuple(failed_keys)
    )


def _preference_identity_for_clip(clip: JsonObject) -> JsonObject:
    """Caption-gated preference identity frozen into the capture payload.

    The vector recorded here is the EXACT float32 vector the shared scorer
    consumed for this candidate (attached by the ranking stage) -- never a
    second, independently computed embedding. When preference scoring did not
    run, no vector identity is claimed. The raw embedding text is frozen too
    so the identity is self-verifiable against the formal ledger row.
    """
    from app.services.reranker import (
        clip_scenario_keys,
        preference_embedding_text,
    )

    frame = clip.get("best_frame")
    best = frame if isinstance(frame, dict) else {}
    caption = str(best.get("caption") or clip.get("caption") or "").strip()
    emotion = str(
        best.get("emotional_core") or clip.get("emotional_core") or ""
    ).strip()
    scene = str(best.get("scene_type") or clip.get("scene_type") or "").strip()
    identity: JsonObject = {
        "embedding_text": preference_embedding_text(
            caption=caption, emotion=emotion, scene_type=scene
        ),
        "embedding_text_sha256": clip.get("preference_text_sha256"),
        "embedding_model": "nomic-embed-text:latest",
        "scenario_keys": clip_scenario_keys(clip),
        "vector_float32_b64": clip.get("preference_vector_b64"),
        "vector_sha256": clip.get("preference_vector_sha256"),
        "scoring_input_committed": bool(clip.get("scoring_input_committed", False)),
    }
    frozen_b64 = identity["vector_float32_b64"]
    frozen_sha = identity["vector_sha256"]
    if frozen_b64 and frozen_sha:
        import base64 as b64mod

        decoded = b64mod.b64decode(frozen_b64, validate=True)
        actual_sha = hashlib.sha256(decoded).hexdigest()
        if actual_sha != frozen_sha:
            # Corrupt or tampered vector identity: fail the capture rather
            # than freeze an unverifiable binding.
            raise ValueError("preference vector identity checksum mismatch")
    return identity


def _capture_payload_for_clip(
    context: RankCaptureContext,
    clip: JsonObject,
    feature: CurveFeatureResult | None,
    runtime_snapshot: JsonObject | None,
) -> JsonObject:
    """Build the immutable capture payload for one post-dedup candidate.

    ``baseline_score`` is the exact no-curve production score the ranking
    computed through the shared scorer for THIS candidate, profile, and
    weights -- never a gif_worthiness placeholder.
    """
    baseline = clip.get("curve_baseline_score")
    if baseline is None:
        baseline = clip.get("final_score", clip.get("gif_worthiness", 0.0))
    if baseline is None:
        raise ValueError("Capture requires a numeric baseline score")
    payload = {
        "run_id": context.run_id,
        "preexport_key": clip["preexport_key"],
        "capture_version": context.capture_version,
        "source_video_sha256": context.source_sha256,
        "start_us": clip["start_us"],
        "end_us": clip["end_us"],
        "anchor_us": clip.get("anchor_us", (clip["start_us"] + clip["end_us"]) // 2),
        "anchor_source": clip.get("anchor_source", "window_midpoint"),
        "candidate_id": clip.get("candidate_id"),
        "clip_id": clip.get("clip_id"),
        "baseline_score": float(baseline),
        "nominal_score": clip.get("curve_nominal_score"),
        "effective_score": clip.get("curve_effective_score"),
        "curve_route": clip.get("curve_route", "BASELINE"),
        "score_profile_version": clip.get("score_profile_version"),
        "capture_status": "CAPTURED",
        "preference_identity": _preference_identity_for_clip(clip),
    }
    if feature is not None:
        payload["source_feature"] = {
            "status": feature.status,
            "feature_version": feature.feature_version,
            "extractor_sha256": feature.extractor_sha256,
            "features": feature.features,
            "actual_timestamps": list(feature.actual_timestamps),
            "input_hash": feature.input_hash,
            "missing_reasons": list(feature.missing_reasons),
            "wall_clock_ms": feature.wall_clock_ms,
        }
        if feature.status != "AVAILABLE":
            payload["capture_status"] = "CAPTURED"
            payload["feature_unavailable_reasons"] = list(feature.missing_reasons)
    if runtime_snapshot:
        payload["runtime_snapshot"] = dict(runtime_snapshot)
    return payload


def _persist_capture_failure(
    conn: sqlite3.Connection, context: RankCaptureContext, clip: JsonObject, payload: JsonObject, exc: Exception
) -> None:
    """Record a versioned failure payload; never raises into the pipeline."""
    from app.services.candidate_capture import persist_capture

    try:
        failure_payload = dict(payload)
        failure_payload["capture_status"] = "FAILED"
        failure_payload["failure_reason"] = str(exc)[:500]
        persist_capture(conn, failure_payload, Path(context.evidence_root))
        conn.commit()
    except Exception:
        print(
            f"  Candidate capture: failure payload could not be recorded for "
            f"{clip.get('preexport_key', '?')}"
        )


def _append_rank_selection_events(
    context: RankCaptureContext,
    clips: list[JsonObject],
    selected_ranks: dict[str, int],
    quality_rejected_ids: set[str],
) -> None:
    """Append scored/selected/not_selected/quality_rejected analysis events.

    ``not_selected`` is a routing fact, never a dislike; ``quality_rejected``
    is a quality gate fact, never an aesthetic negative sample. Best-effort:
    event failures never break the formal output.
    """
    from app.services.candidate_capture import append_candidate_analysis_event

    if not context.enabled or not clips:
        return
    conn = _open_capture_connection(context)
    try:
        from app.services.preference_schema import apply_preference_schema

        apply_preference_schema(conn)
        evidence_root = Path(context.evidence_root)
        for clip in clips:
            record_id = clip.get("analysis_record_id")
            if not record_id:
                continue
            clip_id = str(clip.get("clip_id") or clip.get("candidate_id") or "")
            scored_payload = {
                "run_id": context.run_id,
                "clip_id": clip_id,
                "preexport_key": clip.get("preexport_key"),
                "route": clip.get("curve_route", "BASELINE"),
                "baseline_score": clip.get("baseline_score"),
                "final_score": clip.get("final_score"),
                "source_feature_status": clip.get("source_feature_status"),
            }
            try:
                append_candidate_analysis_event(
                    conn, record_id, "scored", scored_payload, evidence_root
                )
                if clip_id in quality_rejected_ids:
                    kind = "quality_rejected"
                elif clip_id in selected_ranks:
                    kind = "selected"
                else:
                    kind = "not_selected"
                selection_payload = {
                    "run_id": context.run_id,
                    "clip_id": clip_id,
                    "preexport_key": clip.get("preexport_key"),
                    "rank": selected_ranks.get(clip_id),
                    "kind": kind,
                }
                append_candidate_analysis_event(
                    conn, record_id, kind, selection_payload, evidence_root
                )
            except Exception:
                print(
                    f"  Candidate capture: selection event failed for {clip_id}"
                )
        conn.commit()
    finally:
        conn.close()


def _freeze_stage_action_config(
    cfg: JsonObject,
) -> tuple[JsonObject, str]:
    """Canonicalize legacy flat stage config before writing manifest v2."""
    repaired = ActionBoundaryConfig.from_mapping(
        {
            **cfg,
            "action_min_duration_s": cfg.get("min_duration", 2.0),
            "action_max_duration_s": cfg.get("max_duration", 20.0),
        },
        strict=False,
    )
    normalized = {
        "min_duration": repaired.min_duration_s,
        "max_duration": repaired.max_duration_s,
        "action_guard_enabled": repaired.enabled,
        "action_vlm_verify_enabled": repaired.vlm_verify_enabled,
        "action_analysis_version": repaired.analysis_version,
        "action_analysis_window_s": repaired.analysis_window_s,
        "action_preferred_min_duration_s": (
            repaired.preferred_min_duration_s
        ),
        "action_preferred_max_duration_s": (
            repaired.preferred_max_duration_s
        ),
        "action_scan_fps": repaired.scan_fps,
        "action_boundary_confidence_threshold": (
            repaired.boundary_confidence_threshold
        ),
        "action_loop_adjust_s": repaired.loop_adjust_s,
        "action_vlm_min_worthiness": repaired.vlm_min_worthiness,
        "action_fallback_mode": repaired.fallback_mode,
    }
    return freeze_action_config(normalized)


_ARTIFACT_LINEAGE_FIELDS = (
    "artifact_id", "stage_id", "artifact_kind", "sha256", "size_bytes",
)


def _rank_source_artifact_lineage(inputs: JsonObject) -> JsonObject:
    entries = inputs.get("synthesize_manifest", [])
    if not entries or not isinstance(entries[0], dict):
        raise ValueError("rank_dedup requires immutable synthesize artifact lineage")
    ref = entries[0]
    lineage = {field: ref.get(field) for field in _ARTIFACT_LINEAGE_FIELDS}
    if (
        lineage["artifact_kind"] != "synthesize_manifest"
        or any(not isinstance(lineage[field], str) or not lineage[field]
               for field in ("artifact_id", "stage_id", "sha256"))
        or not isinstance(lineage["size_bytes"], int)
        or lineage["size_bytes"] < 0
    ):
        raise ValueError("rank_dedup synthesize artifact lineage is incomplete")
    return lineage


def _write_rank_candidate_ledger(
    work_dir: str,
    quality_moe: JsonObject,
    *,
    source_artifact: JsonObject,
    stage_id: str,
) -> tuple[str, JsonObject]:
    ledger = {
        "schema_version": 1,
        "stage": "rank_input",
        "upstream_artifact": source_artifact,
        "assessed_candidates": quality_moe["assessed_candidates"],
        "assessed_candidates_digest": quality_moe[
            "assessed_candidates_digest"
        ],
    }
    ledger_path = os.path.abspath(
        _save_manifest(
            work_dir, "rank_candidate_ledger", ledger, include_timings=False
        )
    )
    with open(ledger_path, "rb") as ledger_file:
        raw = ledger_file.read()
    ledger_ref = {
        "artifact_id": _hash_artifact_id(
            "rank_candidate_ledger", ledger_path, stage_id=stage_id
        ),
        "stage_id": stage_id,
        "artifact_kind": "rank_candidate_ledger",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "upstream_artifact": source_artifact,
    }
    quality_moe["candidate_ledger"] = {"mode": "external", **ledger_ref}
    return ledger_path, ledger_ref


def _rank_video_duration(video_path: str) -> float:
    """Bound visual windows by the first video track, including Matroska's duration tag."""
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=duration:stream_tags=DURATION:format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", video_path,
        ],
        capture_output=True, text=True,
    )
    if probe.returncode != 0:
        raise RuntimeError(f"ffprobe failed for rank/dedup: {probe.stderr.strip()}")
    # ffprobe writes stream fields and tags before the container fallback.
    for value in probe.stdout.splitlines():
        try:
            if ":" in value:
                hours, minutes, seconds = value.split(":")
                duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            else:
                duration = float(value)
        except ValueError:
            continue
        if math.isfinite(duration) and duration > 0:
            return duration
    raise RuntimeError("ffprobe returned no usable video duration for rank/dedup")


def _stage_rank_dedup(
    video_path: str,
    export_dir: str,
    work_dir: str,
    cfg: JsonObject,
    inputs: JsonObject,
    config_data: JsonObject | None = None,
) -> JsonObject:
    """Guard synthesized windows, then dedup and assign stable clip IDs.

    The transition decision belongs here, before any embedding/temporal
    deduplication or fan-out.  ``gif_clip`` only exports these clean windows.
    """
    synth_manifest = _read_upstream_manifest(inputs, "synthesize_manifest", "rank_dedup")
    source_artifact = _rank_source_artifact_lineage(inputs)
    rank_stage_id = str(
        (config_data or {}).get("_stage_id") or "standalone-rank-stage"
    )
    _attach_live_vlm_base_url(cfg, config_data)
    vlm_model = str(((config_data or {}).get("vlm") or {}).get("model") or "")
    score_calibrator = _resolve_score_calibrator(cfg, vlm_model)
    clips = synth_manifest.get("clips", [])
    scored_frames = synth_manifest.get("scored_frames", [])
    sampling_arms = synth_manifest.get("sampling_arms")
    trace = DedupTrace(union=sampling_arms is not None) if cfg.get("dedup_trace_enabled") is True else None
    evidence_by_arm = {}
    if sampling_arms is not None:
        scores_by_ts = {frame["timestamp"]: frame for frame in scored_frames}
        evidence_by_arm = {
            arm: [scores_by_ts[ts] for ts in timestamps if ts in scores_by_ts]
            for arm, timestamps in sampling_arms.items()
        }

    EMBED_SIM_THRESHOLD = cfg["embed_sim_threshold"]
    EMBED_DEDUP_ENABLED = cfg["embed_dedup_enabled"]
    TEMPORAL_DEDUP_ENABLED = cfg["temporal_dedup_enabled"]
    TEMPORAL_DEDUP_MIN_GAP_S = cfg["temporal_dedup_min_gap_s"]
    EMBED_DEDUP_MAX_GAP_S = float(cfg.get("embed_dedup_max_gap_s", 0))
    OUTPUT_RATIO = cfg["output_ratio"]
    MAX_OUTPUT = cfg["max_output"]
    ranking_mode = cfg.get("ranking_mode", "base")
    ranking_metadata = {"ranking_mode": ranking_mode}

    normalized_action, canonical_action_hash = _freeze_stage_action_config(cfg)

    transition_guard = {
        key: 0
        for key in (
            "input",
            "split",
            "trim",
            "drop",
            "unverified",
            "hard_cut",
            "soft_transition",
            "motion",
        )
    }
    action_guard: JsonObject = {
        "action_config_hash": canonical_action_hash,
        "action_analysis_version": int(
            normalized_action["action_analysis_version"]
        ),
        "input": 0,
        "output": 0,
        "cv": 0,
        "extended": 0,
        "trimmed": 0,
        "split": 0,
        "ambient_motion": 0,
        "vlm_checked": 0,
        "vlm_succeeded": 0,
        "vlm_failed": 0,
        "fallback": 0,
        "low_loop_quality": 0,
        "cv_ms": 0.0,
        "vlm_ms": 0.0,
        "total_ms": 0.0,
        "fallback_reasons": {},
    }

    if not clips:
        if ranking_mode == "favorite_similarity":
            ranking_metadata["favorite_ranking"] = _favorite_ranking_empty()
        quality_moe = _quality_moe_summary(
            cfg,
            [],
            input_count=0,
            effective_count=0,
            human_review_count=0,
        )
        ledger_path, _ledger_ref = _write_rank_candidate_ledger(
            work_dir,
            quality_moe,
            source_artifact=source_artifact,
            stage_id=rank_stage_id,
        )
        manifest = {
            "schema_version": 2,
            "stage": "rank_dedup",
            "clip_count": 0,
            "clips": [],
            "transition_guard": transition_guard,
            "action_guard": action_guard,
            "quality_moe": quality_moe,
            "output_key": "rank_dedup",
            **ranking_metadata,
        }
        if trace is not None:
            manifest["dedup_trace"] = trace.finish([])
        manifest_path = _save_manifest(work_dir, "rank_dedup", manifest)
        return {
            "output_key": "rank_dedup",
            "clip_count": 0,
            **ranking_metadata,
            "_artifacts": [
                _make_artifact(manifest_path, "rank_dedup_manifest"),
                _make_artifact(ledger_path, "rank_candidate_ledger"),
            ],
        }

    total_duration = _rank_video_duration(video_path)

    # Use the same transition-first action materializer as direct mode.  One
    # evidence cache is shared by the entire staged call so overlapping
    # candidates reuse the same temporal decode.
    from app.services.action_pipeline import ActionRescoreFailure

    clean_clips: list[JsonObject] = []
    rescore_counts: dict[str, int] = {}
    evidence_cache = TemporalEvidenceCache()
    action_materializer_config = {
        **cfg,
        **normalized_action,
        "action_min_duration_s": normalized_action["min_duration"],
        "action_max_duration_s": normalized_action["max_duration"],
    }
    vlm_cfg: JsonObject | None = None
    vlm_options = _vlm_options(cfg)

    for clip_index, clip in enumerate(clips):
        def resolve_vlm() -> JsonObject:
            nonlocal vlm_cfg
            if vlm_cfg is None:
                raw = (config_data or {}).get("vlm") or {}
                if raw:
                    _validate_vlm_provider(config_data)
                    live = _materialize_vlm_runtime(
                        _resolve_vlm_runtime(config_data), config_data
                    )
                    vlm_cfg = {
                        **raw,
                        "base_url": live.base_url,
                        "model": live.model,
                        "retry_delay_s": live.retry_delay_s,
                    }
                    print(
                        f"  [rank_dedup VLM] model={live.model} "
                        f"base_url={live.base_url}",
                        flush=True,
                    )
                else:
                    vlm_cfg = {
                        "provider": "ollama",
                        "model": "llava:13b",
                        "base_url": OLLAMA_BASE,
                        "retry_delay_s": 2.0,
                    }
            return vlm_cfg

        def frame_scorer(timestamp_s: float, label: str) -> JsonObject | ActionRescoreFailure | None:
            provider = resolve_vlm()
            try:
                with current_timings().span("extract"):
                    extracted = extract_frames(
                        video_path, [timestamp_s], work_dir, workers=1,
                    )[0]
                if not extracted.ok or not os.path.exists(extracted.path):
                    return ActionRescoreFailure("extract_failed")
                frame_path = extracted.path
                with open(frame_path, "rb") as frame_file:
                    image_bytes = frame_file.read()
            except Exception:
                return ActionRescoreFailure("extract_failed")
            if not image_bytes:
                return ActionRescoreFailure("extract_failed")
            payload, error = _score_vlm_frame(
                base_url=provider.get("base_url", OLLAMA_BASE),
                model=provider.get("model", "llava:13b"),
                image_bytes=image_bytes,
                prompt=get_score_prompt(cfg.get("score_prompt_mode", "default"), schema="full"),
                options=_scoring_vlm_options(cfg, "full"),
                threshold=cfg["worthiness_threshold"],
                timestamp=timestamp_s,
                frame_path=frame_path,
                retry_delay_s=float(provider.get("retry_delay_s", 2.0)),
                keep_alive=cfg.get("vlm_keep_alive"),
                schema="full",
                calibrator=score_calibrator,
            )
            if error is not None:
                if error.startswith(("invalid gif_worthiness", "parse_error")):
                    return ActionRescoreFailure("invalid_score")
                return ActionRescoreFailure("service_failed")
            return payload

        def sequence_generator(image_bytes: bytes, prompt: str) -> str:
            provider = resolve_vlm()
            response = httpx.post(
                f"{provider.get('base_url', OLLAMA_BASE)}/api/generate",
                json={
                    "model": provider.get("model", "llava:13b"),
                    "prompt": prompt,
                    "images": [
                        base64.b64encode(image_bytes).decode("utf-8")
                    ],
                    "stream": False,
                    "options": vlm_options,
                },
                timeout=120,
            )
            response.raise_for_status()
            raw_response = response.json().get("response", "")
            return raw_response if isinstance(raw_response, str) else ""

        materialized = materialize_action_candidates(
            video_path=video_path,
            clip=clip,
            scored_frames=(
                evidence_by_arm[clip["sampling_arm"]] if sampling_arms is not None else scored_frames
            ),
            total_duration_s=_temporal_media_duration(
                total_duration, float(cfg["transition_scan_fps"])
            ),
            config=action_materializer_config,
            evidence_cache=evidence_cache,
            frame_scorer=frame_scorer,
            sequence_generator=sequence_generator,
        )
        for candidate in materialized.clips:
            normalized_candidate = dict(candidate)
            if sampling_arms is not None:
                normalized_candidate["sampling_arm"] = clip["sampling_arm"]
            if not bool(normalized_action["action_guard_enabled"]):
                normalized_candidate.setdefault(
                    "action_boundary_mode", "disabled"
                )
                normalized_candidate.setdefault(
                    "action_boundary_confidence", None
                )
                normalized_candidate.setdefault(
                    "action_vlm_verified", False
                )
                normalized_candidate.setdefault(
                    "action_analysis_version",
                    int(normalized_action["action_analysis_version"]),
                )
            clean_clips.append(normalized_candidate)
        for name in transition_guard:
            transition_guard[name] += int(
                materialized.transition_metrics.get(name, 0)
            )
        for name in (
            "input",
            "output",
            "cv",
            "extended",
            "trimmed",
            "split",
            "ambient_motion",
            "vlm_checked",
            "vlm_succeeded",
            "vlm_failed",
            "fallback",
            "low_loop_quality",
        ):
            action_guard[name] += int(
                materialized.action_metrics.get(name, 0)
            )
        for name in ("cv_ms", "vlm_ms", "total_ms"):
            elapsed = float(materialized.action_metrics.get(name, 0.0))
            if math.isfinite(elapsed):
                action_guard[name] += max(0.0, elapsed)
        for reason, count in materialized.action_metrics.get("rescore", {}).items():
            rescore_counts[reason] = rescore_counts.get(reason, 0) + int(count)
        reasons = materialized.action_metrics.get("fallback_reasons", {})
        if isinstance(reasons, dict):
            grouped_reasons = action_guard["fallback_reasons"]
            for reason, count in reasons.items():
                reason_key = str(reason)
                grouped_reasons[reason_key] = (
                    int(grouped_reasons.get(reason_key, 0)) + int(count)
                )

    if rescore_counts:
        action_guard["rescore"] = rescore_counts
        summary = ", ".join(f"{key}={value}" for key, value in rescore_counts.items())
        failures = sum(rescore_counts[key] for key in (
            "extract_failed", "service_failed", "invalid_score"
        ))
        if not clean_clips and failures and failures == rescore_counts["attempted"]:
            raise RuntimeError(f"Action rescore failed for every attempted segment ({summary})")
        print(f"  Action rescore: {summary}")
    print(
        f"  Guard: {transition_guard['input']} input -> {len(clean_clips)} clean candidates "
        f"(split={transition_guard['split']}, trim={transition_guard['trim']}, "
        f"drop={transition_guard['drop']}, unverified={transition_guard['unverified']}, "
        f"action_split={action_guard['split']}, fallback={action_guard['fallback']})"
    )
    snap_stats = _apply_boundary_snaps(
        clean_clips, video_path, cfg, evidence_cache,
    )

    dedup_input_count = len(clean_clips)
    min_duration = cfg["min_duration"] if "min_duration" in cfg else normalized_action["min_duration"]
    max_duration = cfg["max_duration"] if "max_duration" in cfg else normalized_action["max_duration"]
    if sampling_arms is not None:
        # Resolve every candidate with its own evidence before comparing arms.
        # Pin the same bounds for quality evaluation, sequencing and export.
        windows: dict[tuple[float, float], tuple[float, dict[str, Any]]] = {}
        min_duration = float(min_duration)
        for clip in clean_clips:
            window = resolve_export_window(
                clip,
                total_duration_s=total_duration,
                min_duration_s=min_duration,
                max_duration_s=max_duration,
                single_frame_max_duration_s=cfg.get("single_frame_max_duration_s"),
            )
            if not clip.get("guarded_export_window") and window.duration_s < min_duration - 1e-6:
                if trace is not None:
                    trace.add(clip, window=window)
                continue
            key = (round(window.start_s, 6), round(window.end_s, 6))
            base = _clip_base_export_payload(clip, cfg) or {}
            score = float(base["final_score"] if "final_score" in base else clip["gif_worthiness"])
            if trace is not None:
                trace.add(clip, window=window, score=score)
            if key not in windows or score > windows[key][0]:
                if trace is not None and key in windows:
                    trace.same_window(windows[key][1], clip)
                clip.update(
                    start_ts=window.start_s, end_ts=window.end_s, resolved_export_window=True,
                )
                windows[key] = (score, clip)
            elif trace is not None:
                trace.same_window(clip, windows[key][1])
        clean_clips = [clip for _, clip in windows.values()]
    elif trace is not None:
        for clip in clean_clips:
            trace.add(clip)

    # Task 3: freeze candidate identities right after boundary snaps so dedup
    # works on stable identities; the post-dedup call below re-verifies the
    # frozen preexport keys (idempotent with capture enabled).
    _assign_candidate_identities(clean_clips, video_path, cfg=cfg)

    # Embedding dedup
    embedding_deduped_count = len(clean_clips)
    duplicate_groups: list[JsonObject] = []
    deduped_clips = list(clean_clips)
    if sampling_arms is None and EMBED_DEDUP_ENABLED and len(clean_clips) > 1:
        clip_embeddings = _compute_clip_embeddings(clean_clips)
        deduped_clips, duplicate_groups = embedding_dedup_clips(
            clean_clips,
            clip_embeddings,
            threshold=EMBED_SIM_THRESHOLD,
            max_gap_s=EMBED_DEDUP_MAX_GAP_S,
            on_duplicate=trace.embedding if trace is not None else None,
        )
        embedding_deduped_count = len(deduped_clips)
        print(f"  Embedding dedup: {len(clean_clips)} -> {len(deduped_clips)} clips")

    # Temporal dedup
    if sampling_arms is None and TEMPORAL_DEDUP_ENABLED and len(deduped_clips) > 1:
        deduped_clips = temporal_dedup_clips(
            deduped_clips, min_gap_s=TEMPORAL_DEDUP_MIN_GAP_S,
            on_duplicate=trace.temporal if trace is not None else None,
        )
        print(f"  Temporal dedup: {len(deduped_clips)} clips remain")

    # Evaluate quality on the full post-dedup set, then truncate for export.
    # Direct mode uses the same order so report_only evidence and active
    # soft-reject share one candidate population across both pipelines.
    _assign_candidate_identities(deduped_clips, video_path, cfg=cfg)
    trace_payload = trace.finish(deduped_clips) if trace is not None else None
    deduped_clips, quality_moe = _evaluate_quality_pipeline_candidates(
        deduped_clips,
        video_path=video_path,
        cfg=cfg,
        work_dir=work_dir,
    )
    ledger_path, _ledger_ref = _write_rank_candidate_ledger(
        work_dir,
        quality_moe,
        source_artifact=source_artifact,
        stage_id=rank_stage_id,
    )

    # Task 3/P1 remediation: the shared scorer runs for ALL post-dedup
    # candidates first; capture then freezes the EXACT no-curve production
    # baseline (plus nominal/effective) that the ranking itself used -- not
    # a gif_worthiness placeholder -- before output truncation.
    deduped_count = len(deduped_clips)
    multi_frame_count = sum(
        1 for c in clean_clips if int(c.get("frame_count", 1)) > 1
    )

    capture_context = _rank_capture_context(video_path, cfg, rank_stage_id)
    if capture_context.enabled:
        # Features are extracted and mounted BEFORE the shared ranking so the
        # curve probability (nominal/effective) is computed from THIS run's
        # source features, then capture freezes the exact scores afterwards.
        mount_source_features(capture_context, deduped_clips)

    deduped_clips = _rank_pipeline_clips(deduped_clips, cfg)
    full_rank_input = list(deduped_clips)

    capture_batch = capture_rank_candidates(capture_context, deduped_clips)
    if capture_context.enabled:
        print(
            f"  Candidate capture: {len(capture_batch.captures)} captured, "
            f"{len(capture_batch.failed_preexport_keys)} failed"
        )
        if capture_batch.failed_preexport_keys:
            print(
                "  Candidate capture failed keys: "
                + ", ".join(key[:12] for key in capture_batch.failed_preexport_keys)
            )
        if capture_context.mode == "active":
            # Active curve mode requires complete capture: candidates whose
            # evidence could not be persisted must not reach protected output.
            failed_set = set(capture_batch.failed_preexport_keys)
            deduped_clips = [
                clip
                for clip in deduped_clips
                if clip.get("capture_status") == "CAPTURED"
                and clip.get("analysis_record_id")
                and clip.get("preexport_key")
                and str(clip.get("preexport_key")) not in failed_set
            ]
            if full_rank_input and not deduped_clips:
                raise RuntimeError("active candidate capture failed for every ranked candidate")

    if ranking_mode == "favorite_similarity":
        deduped_clips, ranking_metadata["favorite_ranking"] = _rank_by_favorites(
            deduped_clips,
            video_path=video_path,
            total_duration=total_duration,
            min_duration=min_duration,
            max_duration=max_duration,
            single_frame_max_duration=_single_frame_cap(cfg, max_duration),
        )

    output_count = _planned_output_count(
        len(deduped_clips), OUTPUT_RATIO, MAX_OUTPUT
    )
    deduped_clips = deduped_clips[:output_count]
    for i, clip in enumerate(deduped_clips):
        clip["rank"] = i + 1
    assign_export_sequences(
        deduped_clips,
        total_duration_s=total_duration,
        min_duration_s=min_duration,
        max_duration_s=max_duration,
        single_frame_max_duration_s=cfg.get("single_frame_max_duration_s"),
    )

    # Task 3: append selection events after ranking and the output cap.
    selected_ranks = {
        str(clip.get("clip_id") or clip.get("candidate_id") or ""): clip["rank"]
        for clip in deduped_clips
    }
    assessed_ids = {
        str(entry.get("candidate_id"))
        for entry in (quality_moe.get("assessed_candidates") or [])
        if isinstance(entry, dict) and entry.get("candidate_id")
    }
    returned_ids = {
        str(clip.get("candidate_id") or clip.get("clip_id") or "")
        for clip in full_rank_input
    }
    _append_rank_selection_events(
        capture_context,
        full_rank_input,
        selected_ranks,
        assessed_ids - returned_ids,
    )

    print(f"  Final: {len(deduped_clips)} deduped clips")

    manifest = {
        "schema_version": 2,
        "stage": "rank_dedup",
        "clip_count": len(deduped_clips),
        "clips": deduped_clips,
        "transition_guard": transition_guard,
        "boundary_snap": snap_stats,
        "action_guard": action_guard,
        "quality_moe": quality_moe,
        "output_key": "rank_dedup",
        **ranking_metadata,
    }
    if trace_payload is not None:
        manifest["dedup_trace"] = trace_payload
    if capture_context.enabled:
        manifest["candidate_capture"] = {
            "enabled": True,
            "mode": capture_context.mode,
            "captured": len(capture_batch.captures),
            "failed_preexport_keys": list(capture_batch.failed_preexport_keys),
        }
    manifest_path = _save_manifest(work_dir, "rank_dedup", manifest)

    return {
        "output_key": "rank_dedup",
        "clip_count": len(deduped_clips),
        "dedup_input_clips": dedup_input_count,
        "embedding_deduped_clips": embedding_deduped_count,
        "deduped_clips": deduped_count,
        "duplicate_groups": duplicate_groups,
        "multi_frame_clips": multi_frame_count,
        "planned_output_count": output_count,
        **ranking_metadata,
        "_artifacts": [
            _make_artifact(manifest_path, "rank_dedup_manifest"),
            _make_artifact(ledger_path, "rank_candidate_ledger"),
        ],
    }


def _favorite_ranking_empty() -> JsonObject:
    print("  Favorite ranking: fallback (no_candidates, candidates=0)", flush=True)
    return {"status": "fallback", "reason": "no_candidates", "candidate_count": 0}


def _rank_by_favorites(
    clips: list[JsonObject], *, video_path: str, total_duration: float,
    min_duration: float, max_duration: float, single_frame_max_duration: float,
) -> tuple[list[JsonObject], JsonObject]:
    if not clips:
        return clips, _favorite_ranking_empty()

    windows = []
    for clip in clips:
        window = resolve_export_window(
            clip,
            total_duration_s=total_duration,
            min_duration_s=min_duration,
            max_duration_s=max_duration,
            single_frame_max_duration_s=single_frame_max_duration,
        )
        windows.append((window.start_s, window.end_s))

    try:
        from app.services.favorite_rank import rerank_with_favorites

        ordered, diagnostics = rerank_with_favorites(clips, video_path=video_path, windows=windows)
    except ImportError as exc:
        ordered = clips
        diagnostics = {"status": "fallback", "reason": f"favorite ranking import failed: {exc}"}
    diagnostics = {"candidate_count": len(clips), **diagnostics}
    details = diagnostics.get("reason") or f"references={diagnostics.get('reference_count', 0)}"
    print(f"  Favorite ranking: {diagnostics['status']} (candidates={len(clips)}, {details})", flush=True)
    return ordered, diagnostics
