"""One fixed candidate population, one chronology, four protected memory comparisons."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
import math
from typing import Any

from app.services.agent_memory.library import MAX_HISTORY, MAX_TARGETS
from app.services.agent_memory.ranking import Episode, RATINGS, WEIGHTS, recall
from .data import Clip, require


Row = dict[str, Any]
CHANNELS = {"text": ("text",), "motion": ("motion",), "edit": ("edit",), "memory": tuple(WEIGHTS)}
ARMS = ("chronological", "score", *CHANNELS)


@dataclass(frozen=True)
class Target:
    film: int
    group: int
    opened: int
    completed: int
    rows: tuple[Clip, ...]  # Always chronological.
    history: tuple[Clip, ...]
    eligible: tuple[int, ...]


def targets(clips: list[Clip]) -> list[Target]:
    """Group aliases before computing the first and last activity of each source."""
    require(bool(clips) and len({c.item.candidate_id for c in clips}) == len(clips),
            "Expected distinct optimization candidates")
    films: dict[str, list[Clip]] = defaultdict(list)
    starts: dict[int, int] = {}
    ends: dict[int, int] = {}
    for c in clips:
        item = c.item
        require(bool(item.source and item.group and item.candidate_id) and c.label in RATINGS and
                c.start_us < c.end_us and c.first_us <= c.effective_us <= c.last_us and
                (item.score is None or math.isfinite(item.score)), "Bad candidate, group or chronology")
        if films[item.source]:
            require(films[item.source][0].item.origin == item.origin, "Ambiguous source identity")
        films[item.source].append(c)
    ordered = sorted({c.item.origin for c in clips},
                     key=lambda g: (min(c.first_us for c in clips if c.item.origin == g), g))
    groups = {g: j for j, g in enumerate(ordered, 1)}
    for c in clips:
        g = groups[c.item.origin]
        starts[g] = min(starts.get(g, c.first_us), c.first_us)
        ends[g] = max(ends.get(g, c.last_us), c.last_us)
    sequence = sorted(clips, key=lambda c: (-c.effective_us, c.item.candidate_id))
    # An ordinal timeline can be audited without exporting actual review dates.
    clock = {ts: j for j, ts in enumerate(sorted(set(starts.values()) | set(ends.values())), 1)}
    aliases = {s: groups[rows[0].item.origin] for s, rows in films.items()}
    result = []
    for i, source in enumerate(sorted(films, key=lambda s: (starts[aliases[s]], s)), 1):
        g = aliases[source]
        eligible = tuple(n for n in groups.values() if n != g and ends[n] < starts[g])
        active = set(eligible)
        history = tuple(c for c in sequence if groups[c.item.origin] in active)
        rows = tuple(sorted(films[source], key=lambda c: (c.start_us, c.end_us)))
        require(len(rows) <= MAX_TARGETS and len(history) <= MAX_HISTORY,
                "Refusing to truncate candidates or history")
        require(len({(c.start_us, c.end_us) for c in rows}) == len(rows), "Ambiguous chronological order")
        require(all(c.item.source != source and c.item.origin != rows[0].item.origin and
                    c.last_us < starts[g] for c in history), "Same-source, future or unfinished evidence")
        result.append(Target(i, g, clock[starts[g]], clock[ends[g]], rows, history, eligible))
    return result


def _rank(target: Target, history: tuple[Clip, ...]) -> tuple[dict[str, list[int]], Row]:
    """The target's labels never enter a prediction. Each arm shares the identical training rows."""
    rows = target.rows
    chronological = list(range(len(rows)))

    def key(i: int, adjustment: float = 0) -> float:
        score = rows[i].item.score
        return math.inf if score is None else -(score + adjustment)

    current = sorted(chronological, key=key)
    orders = {"chronological": chronological, "score": current}
    query = [rows[i].item for i in current]
    state = recall(query, [Episode(c.item, c.label) for c in history], explain=False)
    require(len(state.history) == len(history), "An invalid donor reached the scoring boundary")
    active = {}
    for arm, channels in CHANNELS.items():
        adjustment, weight = state.combine(channels)
        tail = sorted(range(3, len(current)), key=lambda j: key(current[j], float(adjustment[j])))
        orders[arm] = current[:3] + [current[j] for j in tail]
        active[arm] = sum(int(w > 0 and item.score is not None) for item, w in zip(query, weight, strict=True))
        require(sorted(orders[arm]) == chronological and orders[arm][:3] == current[:3],
                "Candidate population or protected head changed")
    actual = state.suggestions(preserve_top3=True)
    require([x.candidate_id for x in actual] == [rows[i].item.candidate_id for i in orders["memory"]],
            "Full combination disagrees with protected workbench suggestions")
    evidence = {
        "active": active["memory"], "active_by_arm": active,
        "usable_history_films": {x.name: x.films for x in state.channels},
        "missing": {"score": sum(c.score is None for c in query),
                    "text": sum(c.clip is None for c in query),
                    "motion_and_edit": sum(c.dynamics is None for c in query)},
    }
    return orders, evidence


def evaluate(
    clips: list[Clip], progress: Callable[[int, int], None] | None = None,
) -> tuple[list[Row], list[Row]]:
    """Return anonymous full orders and sparse per-donor differences, including unchanged refits."""
    cases = targets(clips)
    aliases = {t.rows[0].item.origin: t.group for t in cases}
    baseline = []
    refits = []
    for t in cases:
        orders, evidence = _rank(t, t.history)
        baseline.append(dict(
            film=t.film, group=t.group, opened=t.opened, completed=t.completed,
            size=len(t.rows), history_rows=len(t.history),
            history_groups=len(t.eligible), eligible_groups=list(t.eligible),
            labels=[c.label for c in t.rows], durations_us=[c.end_us-c.start_us for c in t.rows],
            orders=orders, **evidence,
        ))
        for donor in t.eligible:
            history = tuple(c for c in t.history if aliases[c.item.origin] != donor)
            present = {aliases[c.item.origin] for c in history}
            require(present == set(t.eligible)-{donor} and len(history) < len(t.history),
                    "Incomplete donor withdrawal")
            alternative, _ = _rank(t, history)
            changes = {a: alternative[a] for a in CHANNELS if alternative[a] != orders[a]}
            refits.append(dict(donor=donor, film=t.film, history_rows=len(history), orders=changes))
        if progress:
            progress(t.film, len(cases))
    require(len(refits) == sum(t["history_groups"] for t in baseline), "Missing withdrawal comparison")
    return baseline, refits
