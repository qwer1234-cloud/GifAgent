"""Project the durable review ledger into read-only, revocable memory."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import sqlite3

from app.services.agent_memory.motion_cache import read_motion
from app.services.agent_memory.ranking import Candidate, Episode, RATINGS, Suggestion, recall
from app.services.review_vectors import CLIP_FIELDS, CLIP_JOIN, ReviewProfile, review_clip
from app.services.scoring_events import EFFECTIVE_EVENT_FILTER
from app.services.workbench_reads import id_batches

MAX_HISTORY = 4096
MAX_TARGETS = 256


@dataclass(frozen=True)
class MemoryPreview:
    suggestions: list[Suggestion]
    channel_films: dict[str, int]
    history_size: int
    motion_cache: str
    truncated: bool
    history_limited: bool
    preserved: int


def load_candidates(
    conn: sqlite3.Connection, ids: Sequence[str], *, groups: Mapping[str, str] | None = None,
) -> tuple[dict[str, Candidate], str]:
    """Only read clip retrieval vectors. Legacy and current text hashes use the review gate."""
    profile = ReviewProfile()
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    rows: list[sqlite3.Row] = []
    for marks, batch in id_batches(conn, ids, reserved=2):
        rows.extend(cursor.execute(
            f"""SELECT {CLIP_FIELDS}, c.final_score, c.source_video_sha256, c.artifact_path
                FROM candidate_gifs c {CLIP_JOIN} WHERE c.candidate_id IN ({marks})""",
            (profile.model, profile.dim, *batch)))
    dynamics, state = read_motion(conn, ((r["candidate_id"], r["artifact_path"]) for r in rows))
    items: dict[str, Candidate] = {}
    for row in rows:
        cid, source = row["candidate_id"], row["source_video_sha256"]
        score = row["final_score"]
        if not isinstance(score, (float, int)) or not math.isfinite(score):
            score = None
        items[cid] = Candidate(cid, source, score, review_clip(row), dynamics.get(cid),
                               groups.get(source) if groups else None)
    return items, state


def ratings(
    conn: sqlite3.Connection, *, allowed: frozenset[str] | None = None,
    excluded: frozenset[str] = frozenset(), limit: int = MAX_HISTORY,
) -> dict[str, str]:
    """Latest effective event wins even when it is a skip. A favorite needs a live link."""
    if limit <= 0 or (allowed is not None and not allowed):
        return {}
    # Restrict the candidate pool before materializing any ratings in Python.
    # json_each keeps large host allowlists within SQLite's variable limit.
    where = ""
    params: list[str] = []
    if allowed is not None:
        where = "AND e.target_id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(allowed)))
    params.append(json.dumps(sorted(excluded)))
    rows = conn.execute(
        f"""WITH latest AS (
            SELECT e.target_id, e.rating, e.source_video_sha256, e.created_at, e.event_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY e.target_id ORDER BY e.created_at DESC, e.event_id DESC
                   ) AS position
            FROM preference_events e
            WHERE e.target_type='candidate_gif' {where} AND {EFFECTIVE_EVENT_FILTER}
        )
        SELECT e.target_id, e.rating, f.candidate_id IS NOT NULL
        FROM latest e JOIN candidate_gifs c ON c.candidate_id=e.target_id
        LEFT JOIN favorite_gifs f ON f.candidate_id=e.target_id
        WHERE e.position=1 AND e.source_video_sha256=c.source_video_sha256
          AND e.source_video_sha256<>''
          AND e.source_video_sha256 NOT IN (SELECT value FROM json_each(?))
        ORDER BY e.created_at DESC, e.event_id DESC""", params)
    result: dict[str, str] = {}
    for cid, label, linked in rows:
        if label not in RATINGS or (label == "favorite" and not linked):
            continue
        # Some review versions recorded a coupled Like for a Favorite. Neither
        # a note nor a historical favorite alone proves the current bookmark.
        result[cid] = "favorite" if linked and label == "like" else label
        if len(result) >= limit:
            break
    return result


def preview(
    conn: sqlite3.Connection, candidate_id: str, *,
    allowed: frozenset[str] | None = None, groups: Mapping[str, str] | None = None,
    preserve_top3: bool = True,
) -> MemoryPreview:
    """Rank pending clips of the selected film. Leave an enclosing transaction intact.

    A host can pass an explicit grant for BOTH query and evidence. An empty
    grant never expands to the local desktop's entire library.
    """
    if allowed is not None and candidate_id not in allowed:
        raise LookupError("candidate unavailable")
    conn.execute("SAVEPOINT agent_memory_read")
    try:
        anchor = conn.execute(
            "SELECT source_video_sha256, source_video_path FROM candidate_gifs WHERE candidate_id=?",
            (candidate_id,)).fetchone()
        if not anchor:
            raise LookupError("candidate unavailable")
        src, path = anchor
        excluded = {src}
        if groups and src in groups:
            excluded.update(s for s, group in groups.items() if group == groups[src])
        grant = "AND c.candidate_id IN (SELECT value FROM json_each(?))" if allowed is not None else ""
        params = [src, path]
        if allowed is not None:
            params.append(json.dumps(sorted(allowed)))
        rows = conn.execute(
            f"""SELECT c.candidate_id FROM candidate_gifs c
               WHERE c.source_video_sha256=? AND c.source_video_path=? AND c.status='candidate'
                 {grant}
                 AND NOT EXISTS (SELECT 1 FROM favorite_gifs f WHERE f.candidate_id=c.candidate_id)
               ORDER BY c.final_score DESC NULLS LAST, c.created_at DESC, c.candidate_id DESC
               LIMIT ?""", (*params, MAX_TARGETS + 1))
        ids = [row[0] for row in rows]
        truncated = len(ids) > MAX_TARGETS
        ids = ids[:MAX_TARGETS]
        if not ids:
            return MemoryPreview([], {}, 0, "unused", False, False, 0)
        labels = ratings(conn, allowed=allowed, excluded=frozenset(excluded), limit=MAX_HISTORY + 1)
        history_ids = list(labels)[:MAX_HISTORY]
        items, state = load_candidates(conn, list(dict.fromkeys(ids + history_ids)), groups=groups)
    finally:
        conn.execute("RELEASE agent_memory_read")
    result = recall([items[k] for k in ids], [Episode(items[k], labels[k]) for k in history_ids])
    return MemoryPreview(result.suggestions(preserve_top3=preserve_top3),
                         {p.name: p.films for p in result.channels}, len(result.history), state,
                         truncated, len(labels) > MAX_HISTORY, min(3, len(ids)) if preserve_top3 else 0)
