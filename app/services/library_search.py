"""Phase 4 Task 3: LibrarySearchService -- FTS5 + vector similarity search.

Exposes three public operations:

* ``search(query, limit, offset)`` -- ranked, filtered, paginated search
* ``index_health()`` -- diagnostic coverage report
* ``rebuild_index(batch_size)`` -- resumable FTS5 index rebuild
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3

logger = logging.getLogger(__name__)
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

import numpy as np

from app.services.preference_types import (
    REQUIRED_EMBEDDING_DIM,
    REQUIRED_EMBEDDING_MODEL,
)
from app.services.workbench_reads import CLIP_FILTER, clip_vectors, id_batches
from app.services.workbench_schema import (
    IndexHealth,
    RebuildReport,
    SearchPage,
    SearchQuery,
    SearchResultItem,
    apply_search_schema,
)

EmbeddingFn = Callable[[str], list[float]]

#: W8 shadow FTS v2 is strictly opt-in: when this environment variable is set
#: to exactly ``1`` text ranking reads ``candidate_search_fts_v2``; any other
#: value (including unset) keeps the default v1 path unchanged.
FTS_V2_ENV_FLAG = "GIFAGENT_SEARCH_FTS_V2"

FTS_V2_TABLE = "candidate_search_fts_v2"
FTS_V1_TABLE = "candidate_search_fts"


def _fts_v2_enabled() -> bool:
    """Return ``True`` only when the shadow FTS v2 flag is set to ``1``."""
    return os.environ.get(FTS_V2_ENV_FLAG) == "1"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_json_loads(value: str | None, fallback: Any = None) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


# Characters that have special meaning in FTS5 query syntax.
_FTS_SPECIAL = re.compile(r'[\^"()+\-*]|(?:^|\s)(?:AND|OR|NOT|NEAR)(?=\s|$)', re.IGNORECASE)


def _fts_escape(text: str) -> str:
    """Escape free-text so it is safe for an FTS5 MATCH query.

    Each word is double-quoted, which forces literal matching while still
    allowing the FTS5 tokenizer to apply stemming and prefix expansion.
    """
    tokens = text.split()
    if not tokens:
        return '""'
    return " AND ".join(f'"{t}"' for t in tokens if t.strip())


def _parse_tags(tags_json: str | None) -> list[str]:
    v = _safe_json_loads(tags_json, [])
    return list(v) if isinstance(v, list) else []


def _parse_summary(vlm_json: str | None) -> str:
    v = _safe_json_loads(vlm_json, {})
    if isinstance(v, dict):
        return v.get("caption") or v.get("summary") or ""
    return ""


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class LibrarySearchService:
    """FTS5 + candidate-vector search over the GIF library.

    Parameters
    ----------
    conn : sqlite3.Connection
        Read-write connection to the library database.
    embedder : EmbeddingFn | None
        Optional text-embedding function for vector similarity.  When
        *None*, text search uses FTS ranking only.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        embedder: EmbeddingFn | None = None,
    ):
        self.conn = conn
        self.embedder = embedder
        # Text ranking may fall back if FTS or embeddings are unavailable.
        self._search_diagnostic: str | None = None
        apply_search_schema(conn)

    # ── public API ──────────────────────────────────────────────────────────

    def search(
        self,
        query: SearchQuery,
        *,
        limit: int = 24,
        offset: int = 0,
    ) -> SearchPage:
        """Execute a search.

        1. Exact filters (tags, folder, duration, statuses, dates) are
           applied first as SQL WHERE clauses.
        2. With a non-empty *text* query the results are ranked by a
           combination of FTS5 BM25 score and cosine similarity against
           the query-text embedding.  Falls back to FTS-only when no
           embedder is configured.
        3. Without *text* the results are ordered by ``final_score DESC``
           then ``created_at DESC``.
        """
        self._search_diagnostic = None
        where, params = self._build_filter_where(query)

        # Check for empty result set from filters
        try:
            pre_total = self.conn.execute(
                f"SELECT COUNT(*) FROM candidate_gifs cg WHERE {where}", params
            ).fetchone()[0]
        except sqlite3.OperationalError:
            return SearchPage(items=[], total=0, limit=limit, offset=offset)

        if pre_total == 0:
            return SearchPage(items=[], total=0, limit=limit, offset=offset)

        page: Sequence[tuple[str, float | None]]
        if query.text.strip():
            ranked = self._rank_with_text(where, params, query.text)
            total = len(ranked)
            page = ranked[offset : offset + limit]
        else:
            # Preserve Python slice semantics, including requests past the last page.
            total = pre_total
            start, stop, _ = slice(offset, offset + limit).indices(total)
            page = self._rank_without_text(where, params, max(0, stop - start), start)

        page_ids = [cid for cid, _ in page]
        score_map: dict[str, float | None] = {cid: sc for cid, sc in page}

        # Fetch full row data for page hits
        items = self._fetch_items(page_ids, score_map)

        # Health
        health = self.index_health()
        degraded = not health.complete
        diagnosis = health.diagnosis if degraded else None
        if self._search_diagnostic:
            # v2 reader problems must be visible, not silently swallowed.
            degraded = True
            diagnosis = (
                f"{diagnosis}; {self._search_diagnostic}"
                if diagnosis
                else self._search_diagnostic
            )

        return SearchPage(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            degraded=degraded,
            diagnosis=diagnosis,
        )

    def index_health(self) -> IndexHealth:
        """Inspect FTS5 and vector coverage."""
        try:
            total = self.conn.execute(
                "SELECT COUNT(*) FROM candidate_gifs"
            ).fetchone()[0]
        except sqlite3.OperationalError as exc:
            logger.warning("candidate_gifs table missing or inaccessible in index_health: %s", exc)
            return IndexHealth(
                total_candidates=0, indexed_in_fts=0,
                vectors_available=0, vectors_missing=0,
                complete=True, diagnosis="No candidate_gifs table.",
            )

        try:
            indexed = self.conn.execute(
                "SELECT COUNT(*) FROM candidate_search_fts"
            ).fetchone()[0]
        except sqlite3.OperationalError as exc:
            logger.warning("candidate_search_fts query failed in index_health: %s", exc)
            indexed = 0

        try:
            vectors_avail = self.conn.execute(
                f"""SELECT COUNT(DISTINCT candidate_id)
                   FROM candidate_vectors WHERE {CLIP_FILTER}""",
                (REQUIRED_EMBEDDING_MODEL, REQUIRED_EMBEDDING_DIM),
            ).fetchone()[0]
        except sqlite3.OperationalError as exc:
            logger.warning("candidate_vectors query failed in index_health: %s", exc)
            vectors_avail = 0

        complete = total > 0 and indexed >= total and vectors_avail >= total
        # Trivially healthy when no candidates exist
        if total == 0:
            complete = True

        if not complete:
            parts = []
            if indexed < total:
                parts.append(f"FTS index: {indexed}/{total} candidates indexed")
            if vectors_avail < total:
                parts.append(
                    f"Vectors: {vectors_avail}/{total} candidates have embeddings"
                )
            diagnosis = "; ".join(parts)
        else:
            diagnosis = "All candidates indexed and vectorized."

        return IndexHealth(
            total_candidates=total,
            indexed_in_fts=indexed,
            vectors_available=vectors_avail,
            vectors_missing=total - vectors_avail,
            complete=complete,
            diagnosis=diagnosis,
        )

    def rebuild_index(self, batch_size: int = 200, force: bool = False) -> RebuildReport:
        """Publish the FTS index and its (created_at, candidate_id) cursor together.

        Read up to *batch_size* candidates at a time. All batches share a
        transaction so readers keep seeing the last good index until commit.
        A savepoint also works on autocommit connections and inside a caller's
        transaction.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be positive")

        self.conn.execute("SAVEPOINT rebuild_fts")
        failed = True
        try:
            report = self._rebuild_fts(batch_size, force)
            failed = bool(report.errors)
            return report
        finally:
            # Some SQLite errors (e.g. SQLITE_FULL) abort the whole transaction.
            if self.conn.in_transaction:
                self._finish_fts_rebuild(failed, force)

    def _finish_fts_rebuild(self, failed: bool, force: bool) -> None:
        try:
            if failed:
                self.conn.execute("ROLLBACK TO rebuild_fts")
                if force:
                    # Both row errors and exceptions publishing the new cursor
                    # must let a normal retry revisit earlier changed captions.
                    self.conn.execute(
                        "UPDATE search_index_state SET last_candidate_created_at=NULL WHERE id=1"
                    )
            self.conn.execute("RELEASE rebuild_fts")
        except BaseException:
            # A failed cursor invalidation or commit must not leak a savepoint.
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK TO rebuild_fts")
                self.conn.execute("RELEASE rebuild_fts")
            raise

    def _rebuild_fts(self, batch_size: int, force: bool) -> RebuildReport:
        state = self.conn.execute(
            "SELECT last_candidate_id, last_candidate_created_at FROM search_index_state WHERE id=1"
        ).fetchone()
        last_id = state["last_candidate_id"] if state else None
        last_ts = state["last_candidate_created_at"] if state else None
        total = self.conn.execute("SELECT COUNT(*) FROM candidate_gifs").fetchone()[0]

        resume = not force and total > 0 and last_id is not None and last_ts is not None
        if resume:
            # Each earlier candidate must have exactly one FTS row. Include
            # orphans in COUNT(*) but not in the distinct matched ID count.
            # Newer rows already indexed by the materializer are replaced below.
            indexed, matched, expected = self.conn.execute(
                """SELECT COUNT(*), COUNT(DISTINCT c.candidate_id),
                          (SELECT COUNT(*) FROM candidate_gifs
                           WHERE (created_at, candidate_id) <= (?1, ?2))
                   FROM candidate_search_fts AS f
                   LEFT JOIN candidate_gifs AS c ON c.candidate_id = f.candidate_id
                   WHERE c.candidate_id IS NULL OR (c.created_at, c.candidate_id) <= (?1, ?2)""",
                (last_ts, last_id),
            ).fetchone()
            resume = indexed == matched == expected

        query = """SELECT candidate_id, vlm_summary_json, tags_json, source_video_path,
                          artifact_path, preview_path, created_at FROM candidate_gifs"""
        params: tuple[str, str] | tuple[()] = ()
        if resume and last_id is not None and last_ts is not None:
            query += " WHERE (created_at, candidate_id) > (?, ?)"
            params = (last_ts, last_id)
        rows = self.conn.execute(query + " ORDER BY created_at, candidate_id", params)
        batch = rows.fetchmany(batch_size)
        if not batch and resume:
            return RebuildReport(
                scanned=0, inserted=0, skipped=0, errors=0, last_candidate_id=last_id,
            )

        if resume:
            # The materializer can already have indexed some new candidates.
            # candidate_id is UNINDEXED in FTS5, so delete them in one scan.
            self.conn.execute(
                """DELETE FROM candidate_search_fts WHERE candidate_id IN (
                       SELECT candidate_id FROM candidate_gifs
                       WHERE (created_at, candidate_id) > (?, ?)
                   )""",
                params,
            )
        else:
            self.conn.execute("DELETE FROM candidate_search_fts")
            self.conn.execute("DELETE FROM search_index_state")

        scanned = 0
        errors: list[str] = []
        while batch:
            for row in batch:
                scanned += 1
                try:
                    summary = _parse_summary(row["vlm_summary_json"])
                    tags = _safe_json_loads(row["tags_json"], [])
                    tags_text = " ".join(str(t) for t in (tags or []) if t)
                    source = (
                        row["source_video_path"] or row["artifact_path"] or row["preview_path"] or ""
                    )
                    self.conn.execute(
                        """INSERT INTO candidate_search_fts
                           (candidate_id, summary, tags, source_path) VALUES (?, ?, ?, ?)""",
                        (row["candidate_id"], summary, tags_text, source),
                    )
                except (TypeError, ValueError, OverflowError, sqlite3.Error) as exc:
                    # Never write another batch outside the savepoint if
                    # SQLite aborted our transaction (e.g. SQLITE_FULL).
                    if not self.conn.in_transaction:
                        raise
                    errors.append(f"{row['candidate_id']}: {exc}")
            last = batch[-1]
            batch = rows.fetchmany(batch_size)

        if errors:
            return RebuildReport(
                scanned=scanned, inserted=0, skipped=0, errors=len(errors),
                error_details=errors, last_candidate_id=last_id,
            )
        if not scanned:
            return RebuildReport(scanned=0, inserted=0, skipped=0, errors=0)

        self.conn.execute(
            """INSERT OR REPLACE INTO search_index_state
               (id, last_candidate_id, last_candidate_created_at, indexed_count, total_count, updated_at)
               VALUES (1, ?, ?, ?, ?, ?)""",
            (
                last["candidate_id"], last["created_at"], total, total,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        return RebuildReport(
            scanned=scanned, inserted=scanned, skipped=0, errors=0,
            batch_commits=1, last_candidate_id=last["candidate_id"],
        )

    # ── internal helpers ──────────────────────────────────────────────────

    def _build_filter_where(self, query: SearchQuery) -> tuple[str, list[str | float]]:
        """Build WHERE clause + params for exact filters.

        Returns ``(where_clause, params)`` for use with
        ``SELECT ... FROM candidate_gifs cg WHERE {where_clause}``.
        """
        clauses: list[str] = []
        params: list[str | float] = []

        # Tags -- use json_each for correct JSON array matching
        if query.tags:
            for tag in query.tags:
                clauses.append(
                    "EXISTS (SELECT 1 FROM json_each(cg.tags_json) AS je WHERE je.value = ?)"
                )
                params.append(str(tag))

        # Folder substring match against path columns
        if query.folder:
            pattern = f"%{query.folder}%"
            clauses.append(
                "(cg.source_video_path LIKE ? OR cg.artifact_path LIKE ? "
                "OR cg.preview_path LIKE ?)"
            )
            params.extend([pattern, pattern, pattern])

        # Duration range
        if query.min_duration is not None:
            clauses.append("(cg.end_sec - cg.start_sec) >= ?")
            params.append(query.min_duration)

        if query.max_duration is not None:
            clauses.append("(cg.end_sec - cg.start_sec) <= ?")
            params.append(query.max_duration)

        # Status list
        if query.statuses:
            placeholders = ",".join("?" for _ in query.statuses)
            clauses.append(f"cg.status IN ({placeholders})")
            params.extend(query.statuses)

        # Date range
        if query.created_after is not None:
            clauses.append("cg.created_at >= ?")
            params.append(query.created_after)

        if query.created_before is not None:
            clauses.append("cg.created_at <= ?")
            params.append(query.created_before)

        where_clause = " AND ".join(clauses) if clauses else "1=1"
        return where_clause, params

    def _rank_with_text(
        self, where: str, params: list[str | float], text: str
    ) -> list[tuple[str, float]]:
        """Rank candidates matching *where* by FTS + optional vector score.

        Returns ``[(candidate_id, combined_score), ...]`` sorted descending
        by score.
        """
        fts_query = _fts_escape(text)

        v2 = _fts_v2_enabled()
        fts_table = FTS_V2_TABLE if v2 else FTS_V1_TABLE
        filtered_ids = {
            r["candidate_id"]
            for r in self.conn.execute(
                f"SELECT cg.candidate_id FROM candidate_gifs cg WHERE {where}", params,
            )
        }

        if not filtered_ids:
            return []

        # Query FTS for matching candidates
        fts_results: dict[str, float] = {}
        try:
            fts_rows = self.conn.execute(
                f"""SELECT candidate_id, rank
                   FROM {fts_table}
                   WHERE {fts_table} MATCH ?
                   ORDER BY rank""",
                (fts_query,),
            ).fetchall()
            for row in fts_rows:
                cid = row["candidate_id"]
                if cid in filtered_ids:
                    # Normalize FTS rank: lower raw rank = better match.
                    # Convert so higher = better, range approx [0, 1).
                    fts_results[cid] = 1.0 / (1.0 + abs(row["rank"]))
        except sqlite3.OperationalError as exc:
            logger.warning("FTS query failed for table %s: %s", fts_table, exc)
            if v2:
                # Opt-in v2 mode must surface the failure, not degrade
                # silently to an empty result.
                self._search_diagnostic = "FTS v2 missing"
            else:
                self._search_diagnostic = f"FTS query error: {exc}"

        # Compute vector similarity for filtered candidates
        vec_sims: dict[str, float] = {}
        if self.embedder is not None and fts_results:
            query_vec = self._get_query_vector(text)
            if query_vec is not None:
                vec_sims = self._compute_similarities(list(fts_results), query_vec)
                if len(vec_sims) < len(fts_results):
                    self._search_diagnostic = "Some matching clips lack a usable embedding"
            else:
                self._search_diagnostic = "Query embedding unavailable, using text only"

        # Combine scores
        scored: list[tuple[str, float]] = []
        for cid, fts_score in fts_results.items():
            vec_score = vec_sims.get(cid, 0.0)
            if self.embedder is not None and vec_sims:
                combined = 0.5 * fts_score + 0.5 * vec_score
            else:
                combined = fts_score
            scored.append((cid, combined))

        # Sort descending by score, then candidate_id for stability
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored

    def _rank_without_text(
        self, where: str, params: list[str | float], limit: int, offset: int,
    ) -> list[tuple[str, float | None]]:
        """Rank candidates by ``final_score DESC``, then ``created_at DESC``.

        Returns ``[(candidate_id, final_score), ...]``.
        """
        rows = self.conn.execute(
            f"""SELECT cg.candidate_id, cg.final_score
                FROM candidate_gifs cg
                WHERE {where}
                ORDER BY cg.final_score DESC NULLS LAST,
                         cg.created_at DESC,
                         cg.candidate_id DESC LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
        return [(r["candidate_id"], r["final_score"]) for r in rows]

    def _fetch_items(
        self,
        candidate_ids: list[str],
        score_map: dict[str, float | None],
    ) -> list[SearchResultItem]:
        """Fetch full candidate rows and build ``SearchResultItem`` list."""
        if not candidate_ids:
            return []

        by_id: dict[str, sqlite3.Row] = {}
        for placeholders, batch in id_batches(self.conn, candidate_ids):
            rows = self.conn.execute(
                f"""SELECT candidate_id, preview_path, source_video_path, start_sec, end_sec,
                           vlm_summary_json, tags_json, status, created_at
                    FROM candidate_gifs WHERE candidate_id IN ({placeholders})""",
                batch,
            )
            by_id.update((row["candidate_id"], row) for row in rows)

        items: list[SearchResultItem] = []
        for cid in candidate_ids:
            row = by_id.get(cid)
            if row is None:
                continue
            items.append(
                SearchResultItem(
                    candidate_id=cid,
                    preview_path=row["preview_path"],
                    source_video_path=row["source_video_path"],
                    start_sec=float(row["start_sec"]),
                    end_sec=float(row["end_sec"]),
                    duration=float(row["end_sec"]) - float(row["start_sec"]),
                    summary=_parse_summary(row["vlm_summary_json"]),
                    tags=_parse_tags(row["tags_json"]),
                    status=row["status"],
                    score=score_map.get(cid),
                    created_at=row["created_at"],
                )
            )
        return items

    def _get_query_vector(self, text: str) -> np.ndarray | None:
        """Embed query text into a vector; returns *None* on failure."""
        if self.embedder is None:
            return None
        try:
            vec = np.asarray(self.embedder(text), dtype=np.float32)
            if vec.shape != (REQUIRED_EMBEDDING_DIM,) or not np.isfinite(vec).all():
                return None
            return vec
        except Exception:
            return None

    def _compute_similarities(
        self,
        candidate_ids: list[str],
        query_vec: np.ndarray,
    ) -> dict[str, float]:
        """Compute cosine similarity between *query_vec* and stored vectors.

        Only candidates whose vectors exist in ``candidate_vectors`` are
        scored; missing candidates are omitted from the result dict.
        """
        sims: dict[str, float] = {}
        for cid, vec in clip_vectors(self.conn, candidate_ids):
            # For normalized vectors, cosine similarity = dot product
            sim = float(np.dot(query_vec, vec))
            # Clamp to [0, 1] for safety
            sims[cid] = max(0.0, min(1.0, sim))
        return sims
