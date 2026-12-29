"""Summarize optional rank-stage traces without exposing candidate content."""
from __future__ import annotations

from collections import Counter
import math
from typing import Any

Row = dict[str, Any]
Window = tuple[float, float, float]
_DECISIONS = {
    "timed": {"kept", "embedding", "temporal"},
    "lighthouse_union": {"kept", "short_window", "same_window"},
}


def _check(ok: bool, field: str) -> None:
    if not ok:
        raise ValueError(f"Invalid dedup trace: {field}")


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _window(row: Row) -> Window:
    return round(row["start_ts"], 6), round(row["end_ts"], 6), round(row["peak_ts"], 6)


def _read(rank: Row, mode: str) -> list[Row] | None:
    if "dedup_trace" not in rank:
        return None
    trace = rank["dedup_trace"]
    _check(isinstance(trace, dict) and type(trace.get("schema_version")) is int
           and trace["schema_version"] == 1, "schema_version")
    _check(mode in _DECISIONS and trace.get("mode") == mode, "mode")
    rows: list[Row] = trace.get("rows")
    _check(isinstance(rows, list), "rows")
    quality: list[int] = []
    for row in rows:
        _check(isinstance(row, dict) and all(_number(row.get(k)) for k in
               ("start_ts", "end_ts", "peak_ts")) and row["start_ts"] <= row["end_ts"], "window")
        tag = row.get("decision")
        _check(isinstance(tag, str) and tag in _DECISIONS[mode], "decision")
        _check(row.get("score") is None if tag == "short_window" else _number(row.get("score")), "score")
        pos, keeper = row.get("quality_index"), row.get("keeper_index")
        if tag == "kept":
            if type(pos) is not int:
                raise ValueError("Invalid dedup trace: quality_index")
            quality.append(pos)
        else:
            _check(pos is None, "quality_index")
        if tag in {"kept", "short_window"}:
            _check(keeper is None, "keeper_index")
        else:
            _check(type(keeper) is int and 0 <= keeper < len(rows), "keeper_index")
        _check(_number(row.get("similarity")) if tag == "embedding" else row.get("similarity") is None,
               "similarity")
        if tag not in {"embedding", "temporal"}:
            _check(row.get("gap_s") is None, "gap_s")
    _check(sorted(quality) == list(range(len(quality))) and
           len(quality) == rank["quality_moe"]["input_count"], "quality input order")
    for i, row in enumerate(rows):
        k = row.get("keeper_index")
        if k is None:
            continue
        keeper = rows[k]
        _check(keeper["decision"] != "short_window" and keeper["score"] >= row["score"], "winner score")
        if row["decision"] == "same_window":
            _check(_window(row)[:2] == _window(keeper)[:2], "same_window")
            # Ties retain the earlier input. Strict dominance or a decreasing
            # index for an equal score also excludes cycles of replacements.
            _check(keeper["score"] > row["score"] or k < i, "same_window order")
        else:
            allowed = {"kept", "temporal"} if row["decision"] == "embedding" else {"kept"}
            _check(keeper["decision"] in allowed, "keeper decision")
            _check(_number(row.get("gap_s")) and math.isclose(
                abs(row["peak_ts"] - keeper["peak_ts"]), row["gap_s"], abs_tol=1e-6), "gap_s")
    return rows


def compare_traces(left: Row, right: Row, mode: str) -> Row | None:
    """Count transitions for uniquely aligned windows. Missing data is never zero."""
    a, b = _read(left, mode), _read(right, mode)
    if a is None and b is None:
        return None
    report: Row = {}
    for side, rows in (("baseline", a), ("candidate", b)):
        report[side] = None if rows is None else dict(Counter(r["decision"] for r in rows))
    if a is None or b is None:
        return report

    keys_a, keys_b = Counter(map(_window, a)), Counter(map(_window, b))
    common = (keys_a & keys_b).total()
    before, after = ({_window(row): row for row in side} for side in (a, b))
    changes: Counter[str] = Counter()
    paired = score_changed = keeper_changed = 0
    for key in before.keys() & after.keys():
        if keys_a[key] != 1 or keys_b[key] != 1:
            continue
        x, y = before[key], after[key]
        paired += 1
        if x["score"] is not None and y["score"] is not None and x["score"] != y["score"]:
            score_changed += 1
        if x["decision"] != y["decision"]:
            changes[f'{x["decision"]}->{y["decision"]}'] += 1
        ka, kb = x.get("keeper_index"), y.get("keeper_index")
        if ka is not None and kb is not None and _window(a[ka]) != _window(b[kb]):
            keeper_changed += 1
    report.update(common=common, unique_pairs=paired, ambiguous=common - paired,
                  score_changed=score_changed, keeper_window_changed=keeper_changed,
                  decision_changes=dict(sorted(changes.items())), identical=a == b)
    return report
