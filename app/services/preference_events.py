"""P1-4 / P3-1: Append-only feedback events with correction support."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from app.services.favorite_records import (
    claim_corrected_favorite as claim_corrected_favorite,
    remove_linked_favorite as remove_linked_favorite,
)
from app.services.preference_types import (
    FeedbackEvent,
    FeedbackRating,
    RATING_TO_STATUS,
)
from app.services.scenario import json_dumps
from app.services.scoring_events import (
    SCORING_RATINGS as SCORING_RATINGS,
    _EFFECTIVE_EVENT_SQL as _EFFECTIVE_EVENT_SQL,
    load_latest_scoring_events as load_latest_scoring_events,
)

logger = logging.getLogger(__name__)


_VALID_RATINGS = frozenset({"like", "neutral", "dislike", "quality_reject", "skip", "favorite"})


class PairwiseConflict(ValueError):
    """A comparison key has already been used for different input."""


class ReviewConflict(ValueError):
    """A candidate review key was reused for a different request."""


class UndoneEventConflict(ValueError):
    """A correction arrived after the target event was undone."""


def _require_commit_support(conn: sqlite3.Connection) -> None:
    # With Python 3.12+ autocommit=True, commit(), rollback() and the
    # connection context manager silently ignore an explicit SQL BEGIN.
    if getattr(conn, "autocommit", None) is True:
        raise sqlite3.OperationalError("Review transactions do not support autocommit=True")


class ReviewResult(dict[str, str | None]):
    """Keep the replay flag separate from the original JSON response."""

    def __init__(self, body: dict[str, str | None], *, replayed: bool = False) -> None:
        super().__init__(body)
        self.replayed = replayed


def _loser_event_id(winner_event_id: str) -> str:
    """Link two events without changing the schema or trusting free-text notes."""
    return "prefevt_" + uuid.uuid5(uuid.NAMESPACE_URL, "gifagent:pairwise:loser:" + winner_event_id).hex


def _best_effort_enqueue_learning(conn: sqlite3.Connection) -> None:
    """Best-effort learning enqueue AFTER the authoritative feedback commit.

    Gated by the frozen ``curve_learning.enabled`` config: when disabled the
    enqueue is skipped entirely (default-off contract). A queueing failure
    never rolls back user feedback; it only logs a structured warning. No
    training or VLM work happens on the API thread.
    """
    try:
        from app.services.learning_jobs import (
            learning_policy_from_config,
            maybe_enqueue_learning,
        )

        enabled, policy = learning_policy_from_config()
        if not enabled:
            logger.debug("learning enqueue skipped: curve_learning disabled")
            return
        result = maybe_enqueue_learning(conn, policy or None)
        if result.status == "INELIGIBLE":
            logger.debug(
                "learning enqueue ineligible: %s", ",".join(result.reasons)
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "learning enqueue failed (feedback kept): %s: %s",
            type(exc).__name__,
            exc,
        )


class PreferenceEventService:
    def __init__(self, conn: sqlite3.Connection, embed_fn=None) -> None:
        self.conn = conn
        self.embed_fn = embed_fn

    # ── public API ───────────────────────────────────────────────────────────

    def record_feedback(
        self,
        *,
        target_type: str,
        target_id: str,
        rating: FeedbackRating,
        source_video_sha256: str,
        scenario_keys: list[str],
        note: str | None = None,
        update_candidate_status: bool = True,
    ) -> FeedbackEvent:
        """Persist a new feedback event (not a correction)."""
        event = self._insert_feedback(
            event_id=f"prefevt_{uuid.uuid4().hex}",
            target_type=target_type,
            target_id=target_id,
            rating=rating,
            source_video_sha256=source_video_sha256,
            scenario_keys=scenario_keys,
            note=note,
            update_candidate_status=update_candidate_status,
        )
        self.conn.commit()
        self._best_effort_scoring_vector(target_type, target_id, rating)
        _best_effort_enqueue_learning(self.conn)
        return event

    def _apply_review(
        self,
        key: str | None,
        request: tuple[str | None, ...],
        apply: Callable[[], dict[str, str | None]],
    ) -> ReviewResult:
        """Serialize the lookup, state change and receipt, including no-op undo."""
        _require_commit_support(self.conn)
        if self.conn.in_transaction:
            # Entering the connection context would commit a caller's work on
            # replay or roll it back on conflict. Keep legacy unkeyed behavior.
            if key is not None:
                raise sqlite3.OperationalError("Keyed review requires a connection without an active transaction")
        else:
            self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:
            if key is None:
                return ReviewResult(apply())

            # Only the response and hashes are retained. A favorite response
            # includes the original full_path even after undo or file relocation.
            key_hash = hashlib.sha256(key.encode()).hexdigest()
            encoded = json.dumps(request, separators=(",", ":")).encode()
            request_hash = hashlib.sha256(encoded).hexdigest()
            receipt = self.conn.execute(
                "SELECT request_hash, response_json FROM preference_action_receipts WHERE key_hash=?",
                (key_hash,),
            ).fetchone()
            if receipt is not None:
                if receipt["request_hash"] != request_hash:
                    raise ReviewConflict("This idempotency key belongs to a different review action")
                return ReviewResult(json.loads(receipt["response_json"]), replayed=True)

            body = apply()
            saved = self.conn.execute(
                """INSERT INTO preference_action_receipts (key_hash, request_hash, response_json)
                   VALUES (?, ?, ?)""",
                (key_hash, request_hash, json.dumps(body)),
            )
            if saved.rowcount != 1:
                raise sqlite3.IntegrityError("Review receipt was not saved")
            return ReviewResult(body)

    def record_candidate_feedback(
        self,
        candidate_id: str,
        rating: FeedbackRating,
        *,
        note: str | None,
        expected_artifact_path: str | None,
        validate_artifact: Callable[[str | None, str | None], str | None],
        idempotency_key: str | None = None,
    ) -> ReviewResult:
        """Validate the current candidate only for a new rating, never a replay."""
        def insert() -> dict[str, str | None]:
            row = self.conn.execute(
                """SELECT source_video_sha256, scenario_keys_json, artifact_path
                   FROM candidate_gifs WHERE candidate_id=?""",
                (candidate_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"Candidate {candidate_id} not found")
            validate_artifact(row["artifact_path"], expected_artifact_path)
            event = self._insert_feedback(
                event_id=f"prefevt_{uuid.uuid4().hex}", target_type="candidate_gif",
                target_id=candidate_id, rating=rating, note=note,
                source_video_sha256=row["source_video_sha256"],
                scenario_keys=json.loads(row["scenario_keys_json"] or "[]"),
            )
            status = self._read_previous_status("candidate_gif", candidate_id)
            if status is None:
                raise sqlite3.IntegrityError("Candidate status missing after feedback")
            return {
                "event_id": event.event_id, "candidate_id": candidate_id, "rating": rating,
                "status": status,
            }

        result = self._apply_review(
            idempotency_key, ("feedback", candidate_id, rating, note, expected_artifact_path), insert,
        )
        if not result.replayed:
            self._best_effort_scoring_vector("candidate_gif", candidate_id, rating)
            _best_effort_enqueue_learning(self.conn)
        return result

    def record_pairwise(
        self, winner_id: str, loser_id: str, *, idempotency_key: str | None = None,
    ) -> tuple[str, str]:
        """Commit both ratings before vector updates or learning can observe them."""
        if winner_id == loser_id:
            raise ValueError("Winner and loser must be different candidates")
        winner_uuid = (
            uuid.uuid5(uuid.NAMESPACE_URL, "gifagent:pairwise:winner:" + idempotency_key)
            if idempotency_key is not None else uuid.uuid4()
        )
        winner_event_id = f"prefevt_{winner_uuid.hex}"
        loser_event_id = _loser_event_id(winner_event_id)

        _require_commit_support(self.conn)
        self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:
            if idempotency_key is not None:
                # Even after correction or undo, replay must not append new votes.
                existing = dict(self.conn.execute(
                    "SELECT event_id, target_id FROM preference_events WHERE event_id IN (?, ?)",
                    (winner_event_id, loser_event_id),
                ))
                if existing:
                    if existing != {winner_event_id: winner_id, loser_event_id: loser_id}:
                        raise PairwiseConflict("This idempotency key belongs to another comparison")
                    return winner_event_id, loser_event_id

            winner_source, winner_keys = self._pair_candidate(winner_id, "Winner")
            loser_source, loser_keys = self._pair_candidate(loser_id, "Loser")
            # Historical cutoffs must include either both events or neither.
            timestamp = datetime.now(timezone.utc).isoformat()
            self._insert_feedback(
                event_id=winner_event_id, target_type="candidate_gif", target_id=winner_id,
                rating="like", source_video_sha256=winner_source, scenario_keys=winner_keys,
                note=f"pairwise:winner over {loser_id}", created_at=timestamp,
            )
            self._insert_feedback(
                event_id=loser_event_id, target_type="candidate_gif", target_id=loser_id,
                rating="dislike", source_video_sha256=loser_source, scenario_keys=loser_keys,
                note=f"pairwise:loser to {winner_id}", created_at=timestamp,
            )

        self._best_effort_scoring_vector("candidate_gif", winner_id, "like")
        self._best_effort_scoring_vector("candidate_gif", loser_id, "dislike")
        _best_effort_enqueue_learning(self.conn)
        return winner_event_id, loser_event_id

    def _pair_candidate(self, candidate_id: str, role: str) -> tuple[str, list[str]]:
        row = self.conn.execute(
            "SELECT source_video_sha256, scenario_keys_json FROM candidate_gifs WHERE candidate_id=?",
            (candidate_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"{role} {candidate_id} not found")
        keys = json.loads(row["scenario_keys_json"] or "[]")
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise ValueError(f"Invalid scenario keys for {role} {candidate_id}")
        return row["source_video_sha256"], keys

    def _insert_feedback(
        self,
        *,
        event_id: str,
        target_type: str,
        target_id: str,
        rating: FeedbackRating,
        source_video_sha256: str,
        scenario_keys: list[str],
        note: str | None,
        update_candidate_status: bool = True,
        created_at: str | None = None,
    ) -> FeedbackEvent:
        """Append the event and update its target in the caller's transaction."""
        if rating not in _VALID_RATINGS:
            raise ValueError(
                f"Invalid rating {rating!r}; allowed: {sorted(_VALID_RATINGS)}"
            )

        now = created_at or datetime.now(timezone.utc).isoformat()
        previous_status = self._read_previous_status(target_type, target_id)

        inserted = self.conn.execute(
            """INSERT INTO preference_events
               (event_id, target_type, target_id, rating,
                source_video_sha256, scenario_keys_json, note, created_at,
                previous_status, event_kind, supersedes_event_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_id,
                target_type,
                target_id,
                rating,
                source_video_sha256,
                json_dumps(scenario_keys),
                note,
                now,
                previous_status,
                "feedback",
                None,
            ),
        )

        if inserted.rowcount != 1:
            raise sqlite3.IntegrityError("Feedback was not inserted")
        if update_candidate_status and rating in RATING_TO_STATUS:
            new_status = RATING_TO_STATUS[rating]
            updated = self.conn.execute(
                "UPDATE candidate_gifs SET status=?, updated_at=? WHERE candidate_id=?",
                (new_status, now, target_id),
            )
            if previous_status is not None and updated.rowcount != 1:
                raise sqlite3.IntegrityError("Candidate status was not updated")

        return FeedbackEvent(
            event_id=event_id,
            target_type=target_type,  # type: ignore[arg-type]
            target_id=target_id,
            rating=rating,
            event_kind="feedback",
            supersedes_event_id=None,
            source_video_sha256=source_video_sha256,
            created_at=now,
        )

    def correct_feedback(
        self,
        event_id: str,
        replacement: FeedbackRating,
        reason: str,
    ) -> FeedbackEvent:
        """Create a correction that supersedes a prior feedback event.

        The original row is *never* mutated — a new ``correction``-kind event
        is inserted whose ``supersedes_event_id`` points to the original.
        """
        if replacement not in _VALID_RATINGS:
            raise ValueError(
                f"Invalid replacement rating {replacement!r}; "
                f"allowed: {sorted(_VALID_RATINGS)}"
            )

        # Use BEGIN IMMEDIATE to prevent race conditions between the check
        # and the insert below.
        _require_commit_support(self.conn)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            original = self.conn.execute(
                """SELECT target_type, target_id, rating, source_video_sha256, undone_at
                   FROM preference_events WHERE event_id=?""",
                (event_id,),
            ).fetchone()
            if original is None:
                raise ValueError(
                    f"No preference event found with event_id={event_id!r}"
                )
            if original["undone_at"] is not None:
                raise UndoneEventConflict("This feedback has already been undone.")

            # Check if the original event has already been superseded by
            # another correction.  If so, reject the new correction to avoid
            # duplicate/cascading corrections.
            already_superseded = self.conn.execute(
                "SELECT 1 FROM preference_events "
                "WHERE supersedes_event_id=? AND event_kind='correction' LIMIT 1",
                (event_id,),
            ).fetchone()
            if already_superseded is not None:
                raise ValueError("event already corrected")

            now = datetime.now(timezone.utc).isoformat()
            previous_status = self._read_previous_status(
                original["target_type"], original["target_id"]
            )
            is_candidate = original["target_type"] == "candidate_gif"
            if is_candidate and replacement == "favorite":
                new_event_id = claim_corrected_favorite(self.conn, original["target_id"], event_id, now)
            else:
                new_event_id = f"prefevt_{uuid.uuid4().hex}"

            inserted = self.conn.execute(
                """INSERT INTO preference_events
                   (event_id, target_type, target_id, rating,
                    source_video_sha256, scenario_keys_json, note, created_at,
                    previous_status, event_kind, supersedes_event_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_event_id,
                    original["target_type"],
                    original["target_id"],
                    replacement,
                    original["source_video_sha256"],
                    "[]",
                    f"correction: {reason}",
                    now,
                    previous_status,
                    "correction",
                    event_id,
                ),
            )
            if inserted.rowcount != 1:
                raise sqlite3.IntegrityError("Correction was not saved")

            # Update candidate status for the corrected rating.
            if is_candidate and replacement in RATING_TO_STATUS:
                new_status = RATING_TO_STATUS[replacement]
                updated = self.conn.execute(
                    "UPDATE candidate_gifs SET status=?, updated_at=? WHERE candidate_id=?",
                    (new_status, now, original["target_id"]),
                )
                if previous_status is not None and updated.rowcount != 1:
                    raise sqlite3.IntegrityError("Candidate status was not corrected")

            if is_candidate and replacement != "favorite" and original["rating"] in ("favorite", "like"):
                remove_linked_favorite(self.conn, original["target_id"], event_id)

            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

        self._best_effort_scoring_vector(
            original["target_type"], original["target_id"], replacement
        )
        _best_effort_enqueue_learning(self.conn)

        return FeedbackEvent(
            event_id=new_event_id,
            target_type=original["target_type"],
            target_id=original["target_id"],
            rating=replacement,
            event_kind="correction",
            supersedes_event_id=event_id,
            source_video_sha256=original["source_video_sha256"],
            created_at=now,
        )

    def effective_feedback(
        self,
        *,
        before: str | None = None,
    ) -> list[FeedbackEvent]:
        """Return all feedback events that are currently *effective*.

        An event is effective when:
        * It has NOT been undone (``undone_at IS NULL``), **and**
        * No other event points at it via ``supersedes_event_id``.

        When *before* is provided only events created **before** that
        timestamp are considered.
        """
        query = """
            SELECT event_id, target_type, target_id, rating,
                   event_kind, supersedes_event_id,
                   source_video_sha256, created_at
            FROM preference_events e
            WHERE e.undone_at IS NULL
              AND e.event_id NOT IN (
                  SELECT supersedes_event_id FROM preference_events
                  WHERE supersedes_event_id IS NOT NULL
              )
        """
        params: list[str] = []
        if before is not None:
            query += " AND e.created_at < ?"
            params.append(before)
        query += " ORDER BY e.created_at ASC"

        rows = self.conn.execute(query, params).fetchall()
        return [self._row_to_event(r) for r in rows]

    # ── backward-compat aliases (still used by UI / profile builder) ─────────

    def latest_effective_ratings(self) -> dict[str, FeedbackEvent]:
        """Return the most recent effective FeedbackEvent per (type:id).

        Phase 3 update: events that have been superseded by a correction
        are excluded.
        """
        rows = self.conn.execute(
            """SELECT event_id, target_type, target_id, rating,
                      event_kind, supersedes_event_id,
                      source_video_sha256, created_at
               FROM preference_events e
               WHERE e.undone_at IS NULL
                 AND e.event_id NOT IN (
                    SELECT supersedes_event_id FROM preference_events
                    WHERE supersedes_event_id IS NOT NULL
                 )
               ORDER BY e.created_at ASC"""
        ).fetchall()

        result: dict[str, FeedbackEvent] = {}
        for row in rows:
            key = f"{row['target_type']}:{row['target_id']}"
            result[key] = self._row_to_event(row)
        return result

    def undo_last_candidate_action(self, *, idempotency_key: str | None = None) -> ReviewResult:
        """Undo the latest active review, including both sides of an intact pair."""
        result = self._apply_review(idempotency_key, ("undo-last",), self._undo_latest)
        if not result.replayed and result["status"] == "undone":
            _best_effort_enqueue_learning(self.conn)
        return result

    def _undo_latest(self) -> dict[str, str | None]:
        rows = self.conn.execute(
            """SELECT rowid, event_id, target_id, rating, note, previous_status
               FROM preference_events
               WHERE target_type='candidate_gif'
                 AND undone_at IS NULL
                 AND event_kind != 'correction'
                 AND event_id NOT IN (
                    SELECT supersedes_event_id FROM preference_events
                    WHERE supersedes_event_id IS NOT NULL
                 )
               ORDER BY created_at DESC, rowid DESC LIMIT 2"""
        ).fetchall()
        if not rows:
            return {"status": "nothing_to_undo", "event_id": None, "candidate_id": None}

        row = rows[0]
        now = datetime.now(timezone.utc).isoformat()
        later = self._has_later_feedback(row)
        paired = not later and len(rows) == 2 and self._can_undo_pair(rows[1], row)
        self._undo_event(row, now, restore_status=not later)
        if paired:
            self._undo_event(rows[1], now)
        return {
            "status": "undone",
            "event_id": row["event_id"],
            "candidate_id": row["target_id"],
            "rating": row["rating"],
        }

    def _can_undo_pair(self, winner: sqlite3.Row, loser: sqlite3.Row) -> bool:
        # Legacy comparisons and arbitrary user notes have no ID linkage.
        if (
            winner["rating"] != "like" or loser["rating"] != "dislike"
            or winner["target_id"] == loser["target_id"]
            or loser["event_id"] != _loser_event_id(winner["event_id"])
            or winner["note"] != f"pairwise:winner over {loser['target_id']}"
            or loser["note"] != f"pairwise:loser to {winner['target_id']}"
        ):
            return False
        return not self._has_later_feedback(winner)

    def _has_later_feedback(self, row: sqlite3.Row) -> bool:
        # Corrections are excluded from the undo queue but may have changed
        # the current status of either candidate since the comparison.
        return self.conn.execute(
            """SELECT 1 FROM preference_events
               WHERE target_type='candidate_gif' AND target_id=?
                 AND rowid > ? AND undone_at IS NULL LIMIT 1""",
            (row["target_id"], row["rowid"]),
        ).fetchone() is not None

    def _undo_event(self, row: sqlite3.Row, now: str, *, restore_status: bool = True) -> None:
        updated = self.conn.execute(
            """UPDATE preference_events
               SET undone_at=?, undone_reason=? WHERE event_id=? AND undone_at IS NULL""",
            (now, "user_undo", row["event_id"]),
        )
        if updated.rowcount != 1:
            raise sqlite3.IntegrityError("Feedback was not undone")
        # A favorite does not change candidate status. Only a proven link
        # authorizes deletion, even if a free-text note happens to say "favorite".
        if row["rating"] in ("favorite", "like") and remove_linked_favorite(
            self.conn, row["target_id"], row["event_id"],
        ):
            return
        if restore_status and row["previous_status"] is not None:
            restored = self.conn.execute(
                "UPDATE candidate_gifs SET status=?, updated_at=? WHERE candidate_id=?",
                (row["previous_status"], now, row["target_id"]),
            )
            if restored.rowcount != 1 and self._read_previous_status(
                "candidate_gif", row["target_id"]
            ) is not None:
                raise sqlite3.IntegrityError("Candidate status was not restored")

    # ── helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> FeedbackEvent:
        return FeedbackEvent(
            event_id=row["event_id"],
            target_type=row["target_type"],
            target_id=row["target_id"],
            rating=row["rating"],
            event_kind=row["event_kind"],
            supersedes_event_id=row["supersedes_event_id"],
            source_video_sha256=row["source_video_sha256"],
            created_at=row["created_at"],
        )

    def _best_effort_scoring_vector(
        self, target_type: str, target_id: str, rating: str
    ) -> None:
        """Fill missing vectors when a candidate becomes a scoring target."""
        if target_type != "candidate_gif" or rating not in SCORING_RATINGS:
            return
        try:
            existing = self.conn.execute(
                """SELECT 1 FROM candidate_vectors
                   WHERE candidate_id=? AND vector_type='clip' LIMIT 1""",
                (target_id,),
            ).fetchone()
            if existing is not None:
                return
            from app.services.candidate_vectors import upsert_candidate_vector

            upsert_candidate_vector(
                self.conn,
                candidate_id=target_id,
                embed_fn=self.embed_fn,
            )
        except Exception as exc:
            logger.warning(
                "Best-effort scoring vector upsert failed for %s: %s",
                target_id,
                exc,
            )

    def _read_previous_status(
        self, target_type: str, target_id: str
    ) -> str | None:
        if target_type == "candidate_gif":
            candidate_row = self.conn.execute(
                "SELECT status FROM candidate_gifs WHERE candidate_id=?",
                (target_id,),
            ).fetchone()
            return candidate_row["status"] if candidate_row else None
        return None
