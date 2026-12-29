"""Opt-in, numeric-only record of decisions before quality evaluation."""
from __future__ import annotations

from typing import Any

from app.services.clip_dedup import _clip_peak_ts, _clip_score
from app.services.gif_windows import ExportWindow


class DedupTrace:
    """Rows use input order. A keeper may itself lose in a subsequent step."""

    def __init__(self, *, union: bool) -> None:
        self._mode = "lighthouse_union" if union else "timed"
        self._rows: list[dict[str, Any]] = []
        # The stage gives each materialized clip its own dictionary. Never attach
        # tracking metadata to clips, where it could affect downstream hashes.
        self._index: dict[int, int] = {}

    def add(self, clip: dict[str, Any], *, window: ExportWindow | None = None,
            score: float | None = None) -> None:
        """Timed uses the service score. Union leaves short windows unscored."""
        self._index[id(clip)] = len(self._rows)
        self._rows.append({
            "start_ts": window.start_s if window else float(clip["start_ts"]),
            "end_ts": window.end_s if window else float(clip["end_ts"]),
            "peak_ts": _clip_peak_ts(clip),
            "score": score if window else _clip_score(clip),
            "decision": "short_window" if window and score is None else "kept",
            "keeper_index": None,
            "similarity": None,
            "gap_s": None,
            "quality_index": None,
        })

    def _drop(self, clip: dict[str, Any], keeper: dict[str, Any], decision: str) -> dict[str, Any]:
        row = self._rows[self._index[id(clip)]]
        row.update(decision=decision, keeper_index=self._index[id(keeper)])
        return row

    def same_window(self, clip: dict[str, Any], keeper: dict[str, Any]) -> None:
        self._drop(clip, keeper, "same_window")

    def embedding(self, clip: dict[str, Any], keeper: dict[str, Any], similarity: float) -> None:
        row = self._drop(clip, keeper, "embedding")
        row["similarity"] = similarity
        row["gap_s"] = abs(row["peak_ts"] - self._rows[row["keeper_index"]]["peak_ts"])

    def temporal(self, clip: dict[str, Any], keeper: dict[str, Any], gap: float) -> None:
        self._drop(clip, keeper, "temporal")["gap_s"] = gap

    def finish(self, quality_input: list[dict[str, Any]]) -> dict[str, Any]:
        for i, clip in enumerate(quality_input):
            self._rows[self._index[id(clip)]]["quality_index"] = i
        return {"schema_version": 1, "mode": self._mode, "rows": self._rows}
