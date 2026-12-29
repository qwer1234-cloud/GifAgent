"""Score only frozen anonymous permutations. Indices are local to a single film."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from itertools import accumulate
from statistics import mean, median

import numpy as np

from .data import require
from .replay import ARMS, CHANNELS, Row


BUDGETS = ("top1", "top3", "top10", "seconds60")
TARGETS = {"favorite": {"favorite"}, "like": {"like"}, "positive": {"like", "favorite"}}


def prefix(row: Row, arm: str, budget: str) -> list[int]:
    order: list[int] = row["orders"][arm]
    if budget != "seconds60":
        return order[:int(budget.removeprefix("top"))]
    elapsed = accumulate(row["durations_us"][i] for i in order)
    n = next((j for j, t in enumerate(elapsed) if t > 60_000_000), len(order))
    return order[:n]


def _first(row: Row, arm: str, labels: set[str]) -> tuple[int, int] | None:
    elapsed = 0
    for rank, i in enumerate(row["orders"][arm], 1):
        elapsed += row["durations_us"][i]
        if row["labels"][i] in labels:
            return rank, elapsed
    return None


def first_hits(rows: list[Row], arm: str, labels: set[str]) -> Row:
    hits, sources = [], set()
    for row in rows:
        hit = _first(row, arm, labels)
        if hit:
            hits.append(hit)
            sources.add(row["group"])
    result: Row = dict(films=len(hits), groups=len(sources), absent_films=len(rows)-len(hits),
                       mean_rank=None, median_rank=None, mean_seconds=None, vs={})
    if hits:
        ranks = [p for p, _ in hits]
        result.update(mean_rank=round(mean(ranks), 6), median_rank=median(ranks),
                      mean_seconds=round(mean(t for _, t in hits)/1_000_000, 6))
        for ref in ("score", "chronological"):
            prev = [v[0] for r in rows if (v := _first(r, ref, labels))]
            d = [p-q for p,q in zip(ranks, prev, strict=True)]
            result["vs"][ref] = dict(earlier=sum(x < 0 for x in d), later=sum(x > 0 for x in d),
                                     same=d.count(0), total_rank_delta=sum(d))
    return result


def compare(rows: list[Row], arm: str, budget: str, ref: str = "score") -> Row:
    """Compare candidate identities, per-film changes, hit coverage and source-level counts."""
    counts: Counter[str] = Counter(seats=0, member_changes=0, duration_us=0, dislike=0, neutral=0)
    fields = "clips in out net films film_gained film_lost films_up films_down exits_same_count".split()
    stats = {key: Counter(dict.fromkeys(fields, 0)) for key in TARGETS}
    groups: dict[str, Counter[int]] = {key: Counter() for key in TARGETS}
    covered: dict[str, set[int]] = {key: set() for key in TARGETS}
    for row in rows:
        left = set(prefix(row, ref, budget))
        right = set(prefix(row, arm, budget))
        counts["member_changes"] += int(left != right)
        counts["seats"] += len(right)
        counts["duration_us"] += sum(row["durations_us"][i] for i in right)
        labels = row["labels"]
        after, incoming, outgoing = (Counter(labels[i] for i in part)
                                     for part in (right, right-left, left-right))
        counts["dislike"] += after["dislike"]
        counts["neutral"] += after["neutral"]
        for name, target in TARGETS.items():
            metric = stats[name]
            n = sum(after[y] for y in target)
            entered = sum(incoming[y] for y in target)
            exited = sum(outgoing[y] for y in target)
            diff = entered-exited
            metric["clips"] += n
            metric["in"] += entered
            metric["out"] += exited
            metric["net"] += diff
            metric["films"] += int(n > 0)
            metric["film_gained"] += int(n > 0 and n == diff)
            metric["film_lost"] += int(n == 0 and diff < 0)
            metric["films_up"] += int(diff > 0)
            metric["films_down"] += int(diff < 0)
            metric["exits_same_count"] += exited if not diff else 0
            groups[name][row["group"]] += diff
            if n:
                covered[name].add(row["group"])
    for name, m in stats.items():
        delta = groups[name]
        m["groups"] = len(covered[name])
        m["groups_up"] = sum(d > 0 for d in delta.values())
        m["groups_down"] = sum(d < 0 for d in delta.values())
    require(counts["seats"] == counts["dislike"] + counts["neutral"] +
            stats["favorite"]["clips"] + stats["like"]["clips"], "Label totals disagree")
    return {**counts, **{key: dict(value) for key, value in stats.items()}}


def matched(row: Row, template: str, selector: str) -> list[int]:
    """Fill each slot with the selector's best remaining item of precisely the same duration."""
    lengths = row["durations_us"]
    queues: dict[int, deque[int]] = defaultdict(deque)
    for i in row["orders"][selector]:
        queues[lengths[i]].append(i)
    order = [queues[lengths[i]].popleft() for i in row["orders"][template]]
    require(sorted(order) == list(range(row["size"])) and order[:3] == row["orders"]["score"][:3],
            "Matching changed the population or the protected head")
    return order


def duration_controls(rows: list[Row], arm: str) -> Row:
    data = {}
    for template in ("score", arm):
        fixed = []
        for row in rows:
            orders = {name: matched(row, template, name) for name in ("score", arm)}
            fixed.append({**row, "orders": orders})
        data[template] = {budget: compare(fixed, arm, budget) for budget in ("top10", "seconds60")}
    return data


def source_sensitivity(rows: list[Row], arm: str) -> Row:
    """Paired descriptive spread of Top-10 count differences. Never duplicate one alias alone."""
    groups = sorted({r["group"] for r in rows})
    parts = [compare([r for r in rows if r["group"] == g], arm, "top10") for g in groups]
    delta = np.array([[part[label]["net"] for label in TARGETS] for part in parts], dtype=np.int64)
    samples = np.random.default_rng(20261229).integers(0, len(groups), size=(10_000, len(groups)))
    spread = np.quantile(delta[samples].sum(axis=1), [.025, .975], axis=0, method="nearest")
    return dict(net_by_group=[dict(group=g, **{k: part[k]["net"] for k in TARGETS})
                              for g, part in zip(groups, parts, strict=True)],
                paired_95={key: spread[:, j].tolist() for j, key in enumerate(TARGETS)})


def summary(rows: list[Row]) -> Row:
    arms: dict[str, Row] = {}
    for arm in ARMS:
        first = {k: first_hits(rows, arm, v) for k, v in TARGETS.items()}
        scores = {budget: compare(rows, arm, budget) for budget in BUDGETS}
        arms[arm] = dict(first=first, budgets=scores)
        if arm in CHANNELS:
            active = [r["active_by_arm"][arm] for r in rows]
            arms[arm]["evidence"] = dict(usable_rows=sum(active), no_signal_films=active.count(0),
                                         channels=list(CHANNELS[arm]))
            arms[arm]["fixed_duration"] = duration_controls(rows, arm)
            arms[arm]["top10_source_sensitivity"] = source_sensitivity(rows, arm)
    longest = [{**r, "orders": {**r["orders"], "length": sorted(
        range(r["size"]), key=lambda i: -r["durations_us"][i])}} for r in rows]
    return dict(
        films=len(rows), groups=len({r["group"] for r in rows}), clips=sum(r["size"] for r in rows),
        labels=dict(Counter(y for r in rows for y in r["labels"])),
        missing={k: sum(r["missing"][k] for r in rows) for k in rows[0]["missing"]},
        arms=arms,
        memory_vs_text={b: compare(rows, "memory", b, ref="text") for b in BUDGETS},
        longest_first={b: compare(longest, "length", b) for b in ("top10", "seconds60")},
    )


def movements(rows: list[Row]) -> list[Row]:
    """All rank changes relative to original score. All clip references are within-film positions."""
    result = []
    for row in rows:
        base = row["orders"]["score"]
        before = {x: i for i, x in enumerate(base, 1)}
        for arm in ARMS:
            if arm == "score":
                continue
            old = set(prefix(row, "score", "seconds60"))
            new = set(prefix(row, arm, "seconds60"))
            for rank, i in enumerate(row["orders"][arm], 1):
                if rank != before[i] or i in old ^ new:
                    result.append(dict(film=row["film"], group=row["group"], arm=arm, clip=i,
                                       label=row["labels"][i], score_rank=before[i], new_rank=rank,
                                       in_60s_before=i in old, in_60s_after=i in new))
    return result


def _withdrawn_scores(rows: list[Row]) -> Row:
    out = {}
    for arm in CHANNELS:
        metrics = {}
        for budget in BUDGETS:
            diff = compare(rows, arm, budget)
            metrics[budget] = {
                k: {field: diff[k][field] for field in ("clips", "in", "out", "net", "films")}
                for k in TARGETS
            }
        out[arm] = metrics
    return out


def withdrawals(rows: list[Row], refits: list[Row]) -> Row:
    """Removing a donor changes only its eligible targets. Target omission alone never refits."""
    changes = {(r["donor"], r["film"]): r["orders"] for r in refits}
    expected = {(d, r["film"]) for r in rows for d in r["eligible_groups"]}
    require(len(changes) == len(refits) and changes.keys() == expected, "Missing or duplicate donor refit")
    results = []
    for group in sorted({r["group"] for r in rows}):
        retained, with_refits, affected = [], [], []
        for row in rows:
            if row["group"] != group:
                retained.append(row)
            replacement = changes.get((group, row["film"]))
            if replacement is not None:
                require(row["group"] != group, "Self-donor refit")
                affected.append(row["film"])
                row = {**row, "orders": {**row["orders"], **replacement}}
            with_refits.append(row)
        joint = [r for r in with_refits if r["group"] != group]
        results.append(dict(group=group, affected_targets=affected, remaining_films=len(joint),
                            history_only=_withdrawn_scores(with_refits),
                            target_only=_withdrawn_scores(retained), joint=_withdrawn_scores(joint)))
    ranges: Row = {}
    for scenario in ("history_only", "target_only", "joint"):
        ranges[scenario] = {}
        for arm in CHANNELS:
            ranges[scenario][arm] = {}
            for budget in BUDGETS:
                limits = {}
                for label in TARGETS:
                    values = [r[scenario][arm][budget][label]["net"] for r in results]
                    limits[label] = [min(values), max(values)]
                ranges[scenario][arm][budget] = limits
    return dict(refits=len(refits), groups=results, net_ranges=ranges)
