"""Persistent favorite GIFs and their corresponding feedback events."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app.services.favorite_records import (
    FavoriteConflict as FavoriteConflict,
    _favorite_id as _favorite_id,
    _path_key as _path_key,
    _shared_correction_id as _shared_correction_id,
    claim_corrected_favorite as claim_corrected_favorite,
    claim_favorite as claim_favorite,
    remove_linked_favorite as remove_linked_favorite,
)
from app.services.preference_types import FeedbackRating

if TYPE_CHECKING:
    from app.services.preference_events import ReviewResult


class FavoriteService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def current_id(self, candidate_id: str) -> str | None:
        """Read the actual owner, including legacy favorites with independent IDs."""
        row = self.conn.execute(
            "SELECT favorite_id FROM favorite_gifs WHERE candidate_id=?", (candidate_id,),
        ).fetchone()
        return str(row[0]) if row and row[0] else None

    def favorite(self, candidate_id: str, full_path: str) -> dict[str, str | bool]:
        """Direct callers retain their historical favorite rating and explicit path."""
        _, created = self._save(candidate_id, full_path, None, None)
        return {
            "candidate_id": candidate_id, "status": "favorited",
            "full_path": full_path, "created": created,
        }

    def review(
        self, candidate_id: str, *, expected_artifact_path: str | None,
        validate_artifact: Callable[[str | None, str | None], str],
        idempotency_key: str | None = None,
    ) -> ReviewResult:
        """The review API has historically scored a favorite as a single effective like."""
        result, _ = self._save(candidate_id, expected_artifact_path, validate_artifact, idempotency_key)
        return result

    def _save(
        self, candidate_id: str, supplied_path: str | None,
        validate_artifact: Callable[[str | None, str | None], str] | None,
        key: str | None,
    ) -> tuple[ReviewResult, bool]:
        from app.services import preference_events as events

        service = events.PreferenceEventService(self.conn)
        rating: FeedbackRating = "like" if validate_artifact is not None else "favorite"
        created = False

        def insert() -> dict[str, str | None]:
            nonlocal created
            candidate = self.conn.execute(
                """SELECT c.source_video_sha256, c.artifact_path, c.scenario_keys_json, f.favorite_id
                   FROM candidate_gifs c LEFT JOIN favorite_gifs f ON f.candidate_id=c.candidate_id
                   WHERE c.candidate_id=?""", (candidate_id,),
            ).fetchone()
            if candidate is None:
                raise LookupError(f"Candidate {candidate_id} not found")
            path = (
                validate_artifact(candidate["artifact_path"], supplied_path)
                if validate_artifact is not None else supplied_path or ""
            )
            now = datetime.now(timezone.utc).isoformat()
            event_id = f"prefevt_{uuid.uuid4().hex}"
            # Legacy direct imports supplied a path for candidates without an
            # artifact registration. Keep that contract out of the live API.
            created = claim_favorite(
                self.conn, candidate_id, path, event_id, now,
                legacy_path_only=validate_artifact is None and not candidate["artifact_path"],
            )
            if created:
                service._insert_feedback(
                    event_id=event_id, target_type="candidate_gif", target_id=candidate_id,
                    rating=rating, source_video_sha256=candidate["source_video_sha256"],
                    scenario_keys=json.loads(candidate["scenario_keys_json"] or "[]") if rating == "like" else [],
                    note="favorite" if rating == "like" else None,
                    update_candidate_status=False, created_at=now,
                )
            # Persist identity in the existing transaction receipt. The public JSON
            # body remains the original three fields, even for old receipts.
            favorite_id = _favorite_id(event_id) if created else candidate["favorite_id"]
            return {"candidate_id": candidate_id, "status": "favorited",
                    "full_path": path, "favorite_id": favorite_id}

        result = service._apply_review(key, ("favorite", candidate_id, supplied_path), insert)
        if created:
            service._best_effort_scoring_vector("candidate_gif", candidate_id, rating)
            events._best_effort_enqueue_learning(self.conn)
        return result, created
