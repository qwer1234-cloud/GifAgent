"""Recall film-relative feedback. No database, UI, model or media dependencies.

Each channel is a regularized linear associative memory. For a query q the
influence of example i is q (X'X + λI)^-1 x_i' y_i. This lets the UI show
real contributors, including negative ones, instead of guessing a rationale.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
import math

import numpy as np
from numpy.typing import NDArray

from app.services.agent_memory import EDIT_DIM, MOTION_DIM
from app.services.preference_types import REQUIRED_EMBEDDING_DIM

WEIGHTS = {"text": 0.30, "motion": 0.50, "edit": 0.20}
RATINGS = {"favorite": 2.0, "like": 1.0, "neutral": 0.0, "dislike": -1.0}
MIN_FILMS = 3
MAX_ADJUSTMENT = 0.06
RIDGE = 10.0
Array = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class Candidate:
    candidate_id: str
    source: str
    score: float | None
    clip: NDArray[np.float32] | None = None
    dynamics: NDArray[np.float32] | None = None
    group: str | None = None

    @property
    def origin(self) -> str:
        return self.group or self.source


@dataclass(frozen=True, slots=True)
class Episode:
    item: Candidate
    rating: str


@dataclass(frozen=True, slots=True)
class Evidence:
    candidate_id: str
    source: str
    rating: str
    influence: float


@dataclass(frozen=True, slots=True)
class Suggestion:
    candidate_id: str
    original_rank: int
    score: float | None
    delta: float
    channels: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    signals: dict[str, float]


@dataclass(frozen=True)
class Channel:
    name: str
    films: int
    examples: int
    active: NDArray[np.bool_]
    prediction: Array
    influence: Array | None


@dataclass(frozen=True)
class Recall:
    items: tuple[Candidate, ...]
    history: tuple[Episode, ...]
    channels: tuple[Channel, ...]

    def combine(self, names: Sequence[str] = tuple(WEIGHTS)) -> tuple[Array, Array]:
        """Blend only available channels. Zero coverage always means zero adjustment."""
        signal = np.zeros(len(self.items))
        weight = np.zeros_like(signal)
        for part in self.channels:
            if part.name in names:
                weight += part.active * WEIGHTS[part.name]
                signal += part.prediction * WEIGHTS[part.name]
        signal /= np.where(weight > 0, weight, 1)
        return MAX_ADJUSTMENT * np.tanh(signal / 0.35), weight

    def _evidence(self, index: int, weight: float) -> tuple[Evidence, ...]:
        if not weight:
            return ()
        effects = np.zeros(len(self.history))
        for channel in self.channels:
            if channel.influence is not None:
                effects += WEIGHTS[channel.name] * channel.influence[index] / weight
        # Distinct sources help avoid presenting five near-identical neighbours.
        samples: list[Evidence] = []
        seen: set[str] = set()
        for i in np.argsort(-np.abs(effects), kind="stable"):
            if abs(effects[i]) < 1e-10 or len(samples) == 3:
                break
            episode = self.history[i]
            c = episode.item
            if c.origin not in seen:
                samples.append(Evidence(c.candidate_id, c.source, episode.rating, float(effects[i])))
                seen.add(c.origin)
        return tuple(samples)

    def suggestions(self, *, preserve_top3: bool = False) -> list[Suggestion]:
        """Input is in baseline order. Preserve tie order, keep missing scores last."""
        delta, weight = self.combine()
        results = []
        for i, item in enumerate(self.items):
            score = item.score
            if score is None or not math.isfinite(score):
                results.append(Suggestion(item.candidate_id, i + 1, None, 0.0, (), (), {}))
                continue
            signals = {c.name: float(c.prediction[i] * WEIGHTS[c.name] / weight[i])
                       for c in self.channels if c.active[i]}
            results.append(Suggestion(item.candidate_id, i + 1, score, float(delta[i]), tuple(signals),
                                      self._evidence(i, float(weight[i])), signals))
        locked = 3 if preserve_top3 else 0
        return results[:locked] + sorted(
            results[locked:], key=lambda s: -(s.score + s.delta) if s.score is not None else math.inf)


def _feature(item: Candidate, channel: str) -> Array | None:
    v = item.clip if channel == "text" else item.dynamics
    size = REQUIRED_EMBEDDING_DIM if channel == "text" else MOTION_DIM + EDIT_DIM
    if v is None or v.shape != (size,) or not np.isfinite(v).all():
        return None
    if channel == "text":
        return v.astype(np.float64) if np.any(v) else None
    return (v[:MOTION_DIM] if channel == "motion" else v[MOTION_DIM:]).astype(np.float64)


def _within(rows: list[Array], channel: str) -> Array | None:
    x = np.stack(rows)
    x -= x.mean(axis=0)
    if channel != "text":
        scale = x.std(axis=0)
        x = np.divide(x, scale, out=np.zeros_like(x), where=scale > 1e-7)
        np.clip(x, -3.0, 3.0, out=x)
        x -= x.mean(axis=0)
    norm = np.sqrt(np.sum(x * x) / len(x))
    return x / norm if norm > 1e-7 else None


def _project(x: Array, q: Array) -> Array:
    # Pick the smaller positive-definite system. A small library should not
    # need to factor a 768 x 768 matrix for a handful of examples.
    n, d = x.shape
    if n < d:
        return np.asarray(np.linalg.solve(x @ x.T + RIDGE * np.eye(n), x @ q.T).T, dtype=np.float64)
    return np.asarray(np.linalg.solve(x.T @ x + RIDGE * np.eye(d), q.T).T @ x.T, dtype=np.float64)


def _recall_channel(
    name: str, items: Sequence[Candidate], history: Sequence[Episode],
    by_source: dict[str, list[int]], explain: bool,
) -> Channel:
    valid = [(i, f) for i, item in enumerate(items) if (f := _feature(item, name)) is not None]
    prediction = np.zeros(len(items))
    active = np.zeros(len(items), dtype=np.bool_)
    empty = Channel(name, 0, 0, active, prediction, None)
    if len(valid) < 2 or (q := _within([f for _, f in valid], name)) is None:
        return empty
    matrices: list[Array] = []
    targets: list[Array] = []
    train_ids: list[int] = []
    for indices in by_source.values():
        examples = [(i, f) for i in indices if (f := _feature(history[i].item, name)) is not None]
        if len(examples) < 2:
            continue
        y = np.array([RATINGS[history[i].rating] for i, _ in examples])
        if np.ptp(y) == 0 or (x := _within([f for _, f in examples], name)) is None:
            continue
        # Each source has the weight of 32 candidates, regardless of length.
        w = math.sqrt(32 / len(y))
        matrices.append(w * x)
        targets.append(w * (y - y.mean()))
        train_ids.extend(i for i, _ in examples)
    if len(matrices) < MIN_FILMS:
        return Channel(name, len(matrices), len(train_ids), active, prediction, None)
    x, y = np.vstack(matrices), np.concatenate(targets)
    influence = np.zeros((len(items), len(history))) if explain else None
    query_ids = [i for i, _ in valid]
    for start in range(0, len(valid), 128):
        ids = query_ids[start:start + 128]
        effects = _project(x, q[start:start + 128]) * y
        active[ids] = True
        prediction[ids] = effects.sum(axis=1)
        if influence is not None:
            influence[np.ix_(np.asarray(ids), np.asarray(train_ids))] = effects
    return Channel(name, len(matrices), len(train_ids), active, prediction, influence)


def recall(
    candidates: Sequence[Candidate], episodes: Sequence[Episode], *, explain: bool = True,
) -> Recall:
    """One film per call. Reject duplicates and exclude all known aliases before fitting."""
    items = tuple(candidates)
    ids = {c.candidate_id for c in items}
    if len(ids) != len(items) or len({(c.source, c.origin) for c in items}) > 1:
        raise ValueError("expected distinct candidates from one source")
    if not items or not items[0].source:
        return Recall(items, (), ())
    target = items[0]
    history = tuple(e for e in episodes if e.rating in RATINGS and e.item.source
                    and e.item.source != target.source and e.item.origin != target.origin
                    and e.item.candidate_id not in ids)
    if len({e.item.candidate_id for e in history}) != len(history):
        raise ValueError("only one effective rating per candidate is allowed")
    by_source: dict[str, list[int]] = defaultdict(list)
    for i, event in enumerate(history):
        by_source[event.item.source].append(i)
    return Recall(items, history, tuple(
        _recall_channel(name, items, history, by_source, explain) for name in WEIGHTS))
