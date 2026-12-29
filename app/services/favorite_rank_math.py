"""Rank candidates using their baseline scores and favorite-source consensus."""

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

import numpy as np
import numpy.typing as npt

REVISION = "9f2f7e710d6d81056aa5c0a4f04764fec6bb7bda"


def _real_array(values: npt.ArrayLike, name: str, ndim: int) -> npt.NDArray[Any]:
    try:
        array = np.asarray(values)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a {ndim}-D real numeric array") from exc
    if array.ndim != ndim or array.dtype.kind not in "iuf":
        raise ValueError(f"{name} must be a {ndim}-D real numeric array")
    if not np.isfinite(array).all():
        raise ValueError(f"{name} must contain only finite values")
    return array


def percentiles(values: npt.ArrayLike) -> npt.NDArray[np.float64]:
    """Return the average rank percentile for each value in input order."""
    values = _real_array(values, "values", 1)
    sorted_values = np.sort(values)
    lo = np.searchsorted(sorted_values, values, side="left")
    hi = np.searchsorted(sorted_values, values, side="right")
    return (lo + hi - 1) / (2 * max(1, len(values) - 1))


def _group_references(source_ids: Sequence[str], reference_count: int) -> dict[str, list[int]]:
    if isinstance(source_ids, (str, bytes)):
        raise ValueError("source_ids must contain one source ID per reference row")
    sources = tuple(source_ids)
    if len(sources) != reference_count:
        raise ValueError("source_ids must contain one source ID per reference row")
    groups: dict[str, list[int]] = defaultdict(list)
    for index, source in enumerate(sources):
        groups[source].append(index)
    if len(groups) < 3:
        raise ValueError("three independent favorite sources are required")
    return groups


def rank_components(
    base_scores: npt.ArrayLike, vectors: npt.ArrayLike, references: npt.ArrayLike, source_ids: Sequence[str],
) -> tuple[list[int], list[float], list[float], list[float], list[float]]:
    """Return ranked indexes and four score lists in original candidate order."""
    base_scores = _real_array(base_scores, "base_scores", 1)
    vectors = _real_array(vectors, "vectors", 2)
    references = _real_array(references, "references", 2)
    if base_scores.size != vectors.shape[0]:
        raise ValueError("base_scores must contain one score per candidate vector row")
    if vectors.shape[1] == 0 or vectors.shape[1] != references.shape[1]:
        raise ValueError("vectors and references must have the same positive embedding dimension")
    groups = _group_references(source_ids, references.shape[0])
    if vectors.shape[0] == 0:
        return [], [], [], [], []

    # Keep NumPy's input-derived dtype through the dot products and the mean.
    similarities = vectors @ references.T
    by_source = np.stack(
        [similarities[:, indexes].max(axis=1) for indexes in groups.values()], axis=1
    )

    by_source.sort(axis=1)
    preference = by_source[:, -3:].mean(axis=1)
    base_percentiles = percentiles(base_scores)
    preference_percentiles = percentiles(preference)
    blended = 0.70 * base_percentiles + 0.30 * preference_percentiles
    order = np.argsort(-blended, kind="stable")

    return (
        order.tolist(),
        preference.tolist(),
        base_percentiles.tolist(),
        preference_percentiles.tolist(),
        blended.tolist(),
    )


def order_candidates(
    base_scores: npt.ArrayLike, vectors: npt.ArrayLike, references: npt.ArrayLike, source_ids: Sequence[str],
) -> tuple[list[int], list[float]]:
    """Return ranked candidate indexes and preference scores in input order."""
    order, preference_scores, _, _, _ = rank_components(
        base_scores, vectors, references, source_ids
    )
    return order, preference_scores
