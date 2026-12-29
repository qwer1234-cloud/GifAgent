"""Clip-level deduplication helpers for adaptive GIF export."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any, NamedTuple, Sequence

import numpy as np
from numpy.typing import NDArray

# The original dictionaries identify the losing candidate and its immediate
# keeper even when different candidates have identical windows and scores.
_DuplicateObserver = Callable[[dict[str, Any], dict[str, Any], float], None]


def _clip_score(clip: dict[str, Any]) -> float:
    return float(clip.get("final_score") or clip.get("gif_worthiness") or 0.0)


def _clip_peak_ts(clip: dict[str, Any]) -> float:
    best_frame = clip.get("best_frame")
    if isinstance(best_frame, dict) and best_frame.get("timestamp") is not None:
        return float(best_frame["timestamp"])
    if clip.get("start_ts") is not None and clip.get("end_ts") is not None:
        return (float(clip["start_ts"]) + float(clip["end_ts"])) / 2.0
    return float(clip.get("start_ts") or 0.0)


def temporal_dedup_clips(
    clips: list[dict[str, Any]],
    *,
    min_gap_s: float,
    on_duplicate: _DuplicateObserver | None = None,
) -> list[dict[str, Any]]:
    """Keep the highest-scored clip within each peak-time window."""
    if min_gap_s <= 0 or len(clips) <= 1:
        return clips

    kept: list[dict[str, Any]] = []
    kept_peaks: list[float] = []
    for clip in sorted(clips, key=_clip_score, reverse=True):
        peak = _clip_peak_ts(clip)
        for i, kept_peak in enumerate(kept_peaks):
            gap = abs(peak - kept_peak)
            if gap <= min_gap_s:
                if on_duplicate is not None:
                    on_duplicate(clip, kept[i], gap)
                break
        else:
            kept.append(clip)
            kept_peaks.append(peak)
    return kept


class _DedupVector(NamedTuple):
    data: NDArray[np.float32]
    norm: np.float32


def _dedup_vector(value: Any) -> _DedupVector | None:
    """Invalid or missing vectors provide no evidence of duplication."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and any(isinstance(v, (bool, np.bool_)) for v in value):
        return None
    try:
        raw = np.asarray(value)
        if raw.ndim != 1 or not raw.size or raw.dtype.kind not in "iuf":
            return None
        with np.errstate(over="ignore", invalid="ignore"):
            vector = np.asarray(raw, dtype=np.float32)
            norm = np.float32(np.linalg.norm(vector))
    except (TypeError, ValueError, OverflowError):
        return None
    return _DedupVector(vector, norm) if math.isfinite(norm) and norm > 0 else None


def _cosine_similarity(left: _DedupVector, right: _DedupVector) -> float:
    # Preserve the original float32 product and threshold rounding.
    denom = float(left.norm * right.norm) + 1e-8
    return float(np.dot(left.data, right.data) / denom)


def embedding_dedup_clips(
    clips: Sequence[dict[str, Any]],
    embeddings: Sequence[Any],
    *,
    threshold: float,
    max_gap_s: float = 0.0,
    on_duplicate: _DuplicateObserver | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Drop caption-near-duplicates, optionally only when they are nearby.

    ``max_gap_s <= 0`` is the historical rule: any pair at or above
    ``threshold`` collapses, even if the peaks are minutes apart.
    A positive gap keeps distant caption twins as separate scenes.
    """
    if len(clips) != len(embeddings):
        raise ValueError("embeddings must align one-to-one with clips")
    if len(clips) <= 1:
        return list(clips), []
    if not math.isfinite(threshold):
        raise ValueError("embedding similarity threshold must be finite")

    vectors = [_dedup_vector(embedding) for embedding in embeddings]
    invalid = sum(v is None and raw is not None for v, raw in zip(vectors, embeddings))
    if invalid:
        print(f"  Embedding dedup: retained {invalid} candidates with invalid vectors")
    order = sorted(
        range(len(clips)),
        key=lambda index: _clip_score(clips[index]),
        reverse=True,
    )
    kept_indices: list[int] = []
    groups: list[dict[str, Any]] = []
    peaks = [_clip_peak_ts(c) if v is not None else 0.0
             for c, v in zip(clips, vectors)] if max_gap_s > 0 else []
    for idx in order:
        emb = vectors[idx]
        if emb is None:
            kept_indices.append(idx)
            continue
        is_dup = False
        for keeper in kept_indices:
            if peaks and abs(peaks[idx] - peaks[keeper]) > max_gap_s:
                continue
            other = vectors[keeper]
            if other is None or emb.data.shape != other.data.shape:
                continue
            sim = _cosine_similarity(emb, other)
            if not math.isfinite(sim) or sim < threshold:
                continue
            is_dup = True
            if on_duplicate is not None:
                on_duplicate(clips[idx], clips[keeper], sim)
            for group in groups:
                if group["keeper"] == keeper:
                    group["duplicates"].append(idx)
                    group["max_sim"] = max(group["max_sim"], sim)
                    break
            else:
                groups.append(
                    {"keeper": keeper, "duplicates": [idx], "max_sim": sim}
                )
            break
        if not is_dup:
            kept_indices.append(idx)
    return [clips[idx] for idx in kept_indices], groups
