"""Compare grid proposals with query-conditioned proposals without publishing media."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from app.config import get
from app.pipeline.config import extract_config
from app.pipeline.prompts import _scoring_schema, _scoring_vlm_options, get_score_prompt
from app.pipeline.scoring import _resolve_score_calibrator, _score_vlm_frame, frame_passes_keep_gate
from app.pipeline.vlm_runtime import _materialize_vlm_runtime, _resolve_vlm_runtime
from app.services.action_pipeline import materialize_action_candidates
from app.services.clip_merge import merge_scored_frames_into_clips
from app.services.export_ranking import adult_priority_score
from app.services.frame_extract import extract_frames
from app.services.gif_windows import resolve_export_window
from app.services.lighthouse import _official_predictions, _proposal_times, _spread, _uniform_extras
from app.services.temporal_evidence import TemporalEvidenceCache

def _duration(video: Path) -> float:
    result = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=index:format=duration", "-of", "json", str(video),
    ], check=True, capture_output=True, timeout=30)
    data = json.loads(result.stdout)
    duration = float(data["format"]["duration"])
    if not data["streams"] or not math.isfinite(duration) or duration <= 0:
        raise ValueError("无法读取视频时长或视频轨道")
    return duration


def _sample_arms(duration: float, interval: int, budget: int, proposals: list[dict[str, Any]],
                 extra_budget: int = 6) -> tuple[list[float], list[float], dict[str, Any]]:
    grid = [float(t) for t in range(interval, int(duration), interval)]
    baseline = _spread(grid, budget) if grid else [duration / 2]
    semantic = _proposal_times(proposals, duration, extra_budget, baseline)
    effective = min(extra_budget, len(semantic))
    a_extra = _uniform_extras(duration, baseline, effective)
    # On sub-frame-scale videos there may not be enough representable locations.
    effective = min(len(a_extra), len(semantic))
    a_extra = a_extra[:effective]
    # Keep semantic score order until the final count is known, then sort only
    # the reported timestamp set (metadata and sample order stay deterministic).
    b_extra = sorted(semantic[:effective])
    return sorted(baseline + a_extra), sorted(baseline + b_extra), {
        "baseline_times": sorted(baseline), "extra_a_times": a_extra,
        "extra_b_times": b_extra, "requested_extra": extra_budget,
    }


def _score_locations(video: Path, timestamps: list[float], work: Path, cfg: dict[str, Any], snapshot: dict[str, Any]) -> dict[float, dict[str, Any]]:
    runtime = _materialize_vlm_runtime(_resolve_vlm_runtime(snapshot), snapshot)
    schema = _scoring_schema(cfg)
    prompt = get_score_prompt(cfg.get("score_prompt_mode", "default"), schema=schema)
    options = _scoring_vlm_options(cfg, schema)
    calibrator = _resolve_score_calibrator(cfg, runtime.model)
    scored: dict[float, dict[str, Any]] = {}
    frames = extract_frames(str(video), timestamps, str(work), workers=cfg.get("frame_extract_workers", 1))
    for frame in frames:
        if not frame.ok:
            raise ValueError(f"无法解码 {frame.timestamp_s:.2f} 秒处的画面")
        with Image.open(frame.path) as image:
            if ImageStat.Stat(image.convert("L")).mean[0] <= cfg.get("min_brightness", 0):
                continue
        result, error = _score_vlm_frame(
            runtime.base_url, runtime.model, Path(frame.path).read_bytes(), prompt, options,
            cfg["worthiness_threshold"], frame.timestamp_s, frame.path, runtime.retry_delay_s,
            keep_alive=cfg.get("vlm_keep_alive"), schema=schema, calibrator=calibrator,
        )
        if error or result is None:
            raise ValueError(f"视觉评分失败 ({frame.timestamp_s:.2f}s)：{error}")
        if frame_passes_keep_gate(result, worthiness_threshold=cfg["worthiness_threshold"],
                                  sex_act_threshold=cfg.get("sex_act_threshold", 0.0)):
            scored[frame.timestamp_s] = result
    return scored


def _rank_windows(video: Path, timestamps: list[float], scored: dict[float, dict[str, Any]],
                  duration: float, cfg: dict[str, Any], *, export_base: bool = False) -> list[dict[str, Any]]:
    frames = [scored[t] for t in timestamps if t in scored]
    clips = merge_scored_frames_into_clips(
        frames, merge_gap=cfg["merge_gap"], merge_score_threshold=cfg["merge_score_threshold"],
        max_merge_span_s=cfg["max_merge_span_s"], peak_threshold=cfg["merge_peak_threshold"],
    )
    # Only coarse proposals vary. Additional VLM calls during boundary verification
    # would give arms with more split windows a larger inference budget.
    guard_cfg = {**cfg, "action_vlm_verify_enabled": False, "transition_rescore_split_segments": False}
    ranked: list[dict[str, Any]] = []
    for clip in clips:
        candidates = [clip]
        if cfg.get("action_guard_enabled") or cfg.get("transition_guard_enabled"):
            candidates = list(materialize_action_candidates(
                video_path=video, clip=clip, scored_frames=frames, total_duration_s=duration,
                config=guard_cfg, evidence_cache=TemporalEvidenceCache(),
                frame_scorer=_no_extra_scoring, sequence_generator=_no_extra_scoring,
            ).clips)
        for candidate in candidates:
            window = resolve_export_window(
                candidate, total_duration_s=duration, min_duration_s=cfg["min_duration"],
                max_duration_s=cfg["max_duration"], single_frame_max_duration_s=cfg["single_frame_max_duration_s"],
            )
            if window.duration_s > 0:
                score = (adult_priority_score(candidate) if cfg["sex_act_threshold"] > 0
                         else float(candidate["gif_worthiness"]))
                if export_base:
                    from app.pipeline.ranking import _clip_base_export_payload
                    payload = _clip_base_export_payload(candidate, cfg) or {}
                    score = float(payload.get("final_score", candidate["gif_worthiness"]))
                ranked.append(dict(start_s=window.start_s, end_s=window.end_s, score=score))
    ranked.sort(key=lambda w: (-w["score"], w["start_s"]))
    seen = set()
    unique = []
    for w in ranked:
        key = (round(w["start_s"], 3), round(w["end_s"], 3))
        if key not in seen:
            seen.add(key)
            unique.append(w)
    return unique


def _no_extra_scoring(*args: Any) -> Any:
    raise RuntimeError("Additional model calls are disabled in paired experiments")


def generate_windows(video_path: Path, query: str, budget: int, work_dir: Path, *,
                     extra_budget: int = 6) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not 2 <= budget <= 128:
        raise ValueError("每组采样预算须为 2 至 128")
    if not 1 <= extra_budget <= 128:
        raise ValueError("额外采样预算须为 1 至 128")
    work_dir.mkdir(parents=True, exist_ok=True)
    snapshot = {"adaptive": get("adaptive", {}), "vlm": get("vlm", {})}
    cfg = extract_config(snapshot)
    duration = _duration(video_path)
    proposals = _official_predictions(video_path, query, duration, work_dir)
    a, b, metadata = _sample_arms(duration, cfg["sample_interval"], budget, proposals, extra_budget)
    scored = _score_locations(video_path, sorted(set(a + b)), work_dir, cfg, snapshot)
    return (_rank_windows(video_path, a, scored, duration, cfg),
            _rank_windows(video_path, b, scored, duration, cfg), metadata)
