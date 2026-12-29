"""Session-local ordering of an already loaded review folder. Never change a candidate row."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from math import isfinite
from typing import Any
from urllib.parse import quote

import httpx

from app.ui.api_client import API_BASE


Row = dict[str, Any]
TIME = "timeline"
RECOMMENDED = "recommended"
TIME_HINT = "按原片时间查看。切换顺序后可回到上次看到的位置。"
FILTER_HINT = "推荐仅适用于待审核候选，其他状态按时间显示。"


def _score(item: Row) -> float | None:
    value = item.get("final_score")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        score = float(value)
    except OverflowError:
        return None
    return score if isfinite(score) else None


def _memory(anchor: str) -> Row:
    response = httpx.get(
        f"{API_BASE}/api/workbench/candidates/{quote(anchor, safe='')}/agent-memory",
        params={"preserve_top3": True}, timeout=4,
    )
    if response.status_code != 200:
        raise ValueError("memory preview unavailable")
    report = response.json()["memory"]
    if not isinstance(report, dict):
        raise ValueError("invalid memory preview")
    return report


def recommend(rows: list[Row], read: Callable[[str], Row] = _memory) -> tuple[tuple[str, ...], str]:
    """Stable score order, then apply only verified deltas to the current pending tail."""
    scores = {r["candidate_id"]: _score(r) for r in rows}
    known = {k: s for k, s in scores.items() if s is not None}
    if not known:
        return tuple(scores), "没有可用原分，沿用时间顺序。"
    ranked = sorted(known, key=lambda k: -known[k])
    missing = [k for k in scores if k not in known]
    baseline = tuple(ranked + missing)
    suffix = " 缺分项按时间放在末尾。" if missing else ""
    if len(ranked) <= 4:
        return baseline, "按原分从高到低查看。" + suffix
    # The search endpoint is scoped to a source, not necessarily this folder.
    # Never accept an incomplete, stale, cross-folder or truncated comparison.
    if len(rows) > 256:
        return baseline, "超过记忆预览上限，全部按原分查看。" + suffix
    try:
        report = read(ranked[0])
        suggestions = report["suggestions"]
        values = {s["candidate_id"]: s for s in suggestions}
        if (len(values) != len(suggestions) or set(values) != set(scores)
                or report.get("truncated") or report["preserved"] != 3
                or any(scores[k] != s["score"] for k, s in values.items())):
            return baseline, "同片建议与当前待审名单不一致，按原分查看。" + suffix
        if report["history_size"] <= 0 or not any(values[k]["channels"] for k in ranked[3:]):
            return baseline, "有效记忆不足，按原分查看。" + suffix
        adjusted = {}
        for k in ranked[3:]:
            delta = values[k]["delta"]
            if (type(delta) not in (int, float) or not isfinite(delta) or abs(delta) > 0.06
                    or (delta and not values[k]["channels"])):
                raise ValueError("invalid memory adjustment")
            adjusted[k] = known[k] + delta
        tail = sorted(ranked[3:], key=lambda k: -adjusted[k])
        return tuple(ranked[:3] + tail + missing), "保留原分前三，其余按记忆建议查看。" + suffix
    except (httpx.HTTPError, OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return baseline, "记忆暂不可用，按原分查看。" + suffix


@dataclass(frozen=True)
class ReviewOrder:
    """Freeze both orders until a reload, a new folder or new candidates arrive.

    Keep removed IDs in the two sequences so undo restores the original slot.
    Only IDs in the currently returned page are ever displayed or selected.
    """

    folder: str | None = None
    status: str = "candidate"
    mode: str = TIME
    timeline: tuple[str, ...] = ()
    recommended: tuple[str, ...] = ()
    hint: str = ""
    time_cursor: str = ""
    recommendation_cursor: str = ""
    pending: frozenset[str] = frozenset()
    cards: tuple[tuple[str, str], ...] = ()

    def remember(self, candidate_id: str) -> ReviewOrder:
        if not candidate_id or self.status != "candidate" or candidate_id not in self.pending:
            return self
        if self.mode == RECOMMENDED:
            return replace(self, recommendation_cursor=candidate_id)
        return replace(self, time_cursor=candidate_id)

    def display(
        self, rows: list[Row], folder: str | None, status: str, *,
        switch: str | None = None, advance: str = "", undo: bool = False, reload: bool = False,
    ) -> tuple[ReviewOrder, list[Row], str]:
        state = self if self.folder == folder else ReviewOrder(folder=folder, mode=self.mode)
        state = replace(state, status=status)
        first = rows[0]["candidate_id"] if rows else ""
        if status != "candidate":
            return state, rows, advance or first
        live = {r["candidate_id"]: r for r in rows}
        if len(live) != len(rows) or any(r.get("status", "candidate") != "candidate" for r in rows):
            return replace(state, status="mixed"), rows, first
        # Explicit server reloads may update scores, paths and times under the same IDs.
        if reload or not live.keys() <= set(state.timeline):
            state = replace(state, timeline=tuple(live), recommended=(), hint="")
        if switch in (TIME, RECOMMENDED):
            state = replace(state, mode=switch)
        if state.mode == RECOMMENDED and not live.keys() <= set(state.recommended):
            ranking, hint = recommend([live[k] for k in state.timeline if k in live])
            state = replace(state, recommended=ranking, hint=hint)
        order, cursor = ((state.recommended, state.recommendation_cursor)
                         if state.mode == RECOMMENDED else (state.timeline, state.time_cursor))
        if undo:
            restored = live.keys() - state.pending
            if len(restored) == 1:
                cursor = next(iter(restored))
        elif advance and self.folder == folder:
            cursor = advance
        visible = [live[k] for k in order if k in live]
        if cursor not in live:
            # The other view may have rated our bookmark. Resume with its next pending neighbour.
            start = order.index(cursor) + 1 if cursor in order else 0
            cursor = next((k for k in order[start:] if k in live), visible[0]["candidate_id"] if visible else "")
        state = replace(state, pending=frozenset(live)).remember(cursor)
        return state, visible, cursor
