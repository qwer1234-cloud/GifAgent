"""Evaluate user-selected search windows with the production quality policy."""
from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from app import config
from app.pipeline.quality_bridge import _evaluate_quality_pipeline_candidates
from app.quality_moe.config import QualityMoeConfig, freeze_quality_runtime_config
from app.services.transition_guard import guard_candidate_window
from app.task_engine.fingerprints import sha256_file


def check_favorite_search_hits(
    source_path: str | Path, hits: list[dict[str, Any]], *, expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Check the selected intervals as-is, preserving their retrieval identities."""
    if not 1 <= len(hits) <= 5:
        raise ValueError("每次可检查 1 到 5 个检索结果")
    path = Path(source_path).resolve()
    if not path.is_file():
        raise ValueError("原片已离线，请重新选择原片")
    windows: dict[str, dict[str, Any]] = {}
    for hit in hits:
        hit_id = hit["hit_id"]
        start, end = float(hit["start_s"]), float(hit["end_s"])
        if not isinstance(hit_id, str) or not hit_id or hit_id in windows:
            raise ValueError("检索结果标识缺失或重复")
        if not 0 <= start < end or not math.isfinite(end):
            raise ValueError("片段起止时间无效")
        windows[hit_id] = {"hit_id": hit_id, "start_s": start, "end_s": end}

    raw = {"quality_moe": config.get("quality_moe", {})}
    settings = QualityMoeConfig.from_mapping(raw)
    if not settings.enabled:
        items = [dict(item, decision="DISABLED", reasons=[], confidence=None) for item in windows.values()]
        return {"enabled": False, "report_only": settings.report_only, "items": items}

    if settings.judge.get("model_id"):
        raw.update(vlm=config.get("vlm", {}), embedding=config.get("embedding", {}))
        raw = freeze_quality_runtime_config(raw)
    cfg = {"quality_moe": raw["quality_moe"], "_live_vlm_base_url": (raw.get("vlm") or {}).get("base_url")}
    candidates = []
    for hit_id, window in windows.items():
        start, end = window["start_s"], window["end_s"]
        guard = guard_candidate_window(path, start, end, (start + end) / 2, config.get("adaptive", {}))
        # A sampled frame at the out-point belongs to the following window.
        cuts = [boundary.timestamp_s for boundary in guard.boundaries if start < boundary.timestamp_s < end]
        transition_action = guard.transition_action
        if guard.boundaries and not cuts and transition_action in {"trim", "split"}:
            transition_action = "keep"
        window["transition_action"] = transition_action
        window["cut_times"] = cuts
        candidates.append({
            "candidate_id": hit_id, "start_ts": start, "end_ts": end,
            "transition_action": transition_action,
        })
    with TemporaryDirectory(prefix="gifagent-search-quality-") as work:
        _, summary = _evaluate_quality_pipeline_candidates(candidates, video_path=str(path), cfg=cfg, work_dir=work)

    # The normal evaluator hashes the complete source before and after sampling.
    # Hard-gate rejections can skip media reads entirely.
    assessments = summary["assessments"]
    if expected_sha256 is not None:
        digests = {a["provenance"].get("source_file_sha256") for a in assessments}
        actual = {d for d in digests if isinstance(d, str) and len(d) == 64}
        if (actual or {sha256_file(path)}) != {expected_sha256}:
            raise ValueError("原片内容已变化，请重新检索后再送检")
    for assessment in assessments:
        item = windows[assessment["candidate_id"]]
        item.update(
            decision=assessment["effective_decision"],
            reasons=list(dict.fromkeys(assessment["hard_reasons"] + assessment["reason_codes"])),
            confidence=assessment["confidence"],
            summary=assessment["summary"],
            input_hash=assessment["input_hash"],
        )
    return {"enabled": True, "report_only": settings.report_only, "items": list(windows.values())}
