"""Favorite identity and ownership checks within the caller's transaction."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid


class FavoriteConflict(ValueError):
    """An existing favorite has a different candidate or file."""


def _favorite_id(event_id: str) -> str:
    # Old rows have independent random IDs. Never infer ownership from a note.
    return "fav_" + uuid.uuid5(uuid.NAMESPACE_URL, "gifagent:favorite:" + event_id).hex


def _path_key(path: str) -> str:
    # Legacy records can use relative paths, mixed separators or Windows case.
    # Avoid probing the filesystem for every existing favorite.
    return os.path.normcase(os.path.abspath(path))


def claim_favorite(
    conn: sqlite3.Connection, candidate_id: str, full_path: str, event_id: str, now: str,
    *, legacy_path_only: bool = False,
) -> bool:
    """Check both unique constraints inside the caller's write transaction."""
    if not full_path or (not legacy_path_only and not os.path.isfile(full_path)):
        raise FavoriteConflict("The candidate file is missing or unavailable.")
    wanted = _path_key(full_path)
    exists = False
    for owner, stored in conn.execute("SELECT candidate_id, full_path FROM favorite_gifs"):
        matches = _path_key(stored) == wanted
        if owner == candidate_id:
            if not matches:
                raise FavoriteConflict("This candidate is already favorited at a different path.")
            exists = True
        elif matches:
            raise FavoriteConflict("This file is already favorited by another candidate.")
    if exists:
        return False
    inserted = conn.execute(
        """INSERT INTO favorite_gifs (favorite_id, candidate_id, full_path, created_at)
           VALUES (?, ?, ?, ?)""",
        (_favorite_id(event_id), candidate_id, full_path, now),
    )
    if inserted.rowcount != 1:
        raise sqlite3.IntegrityError("Favorite was not saved")
    return True


def _shared_correction_id(favorite_id: str, parent_id: str) -> str:
    """Bind an additional correction to this favorite without changing its public ID."""
    name = "gifagent:favorite:correction:" + json.dumps([favorite_id, parent_id])
    return "prefevt_" + uuid.uuid5(uuid.NAMESPACE_URL, name).hex


def claim_corrected_favorite(conn: sqlite3.Connection, candidate_id: str, parent_id: str, now: str) -> str:
    """Claim a current file and return the event ID for the enclosing transaction."""
    row = conn.execute(
        """SELECT c.artifact_path,f.favorite_id FROM candidate_gifs c
           LEFT JOIN favorite_gifs f ON f.candidate_id=c.candidate_id WHERE c.candidate_id=?""",
        (candidate_id,),
    ).fetchone()
    if row is None:
        raise FavoriteConflict("The candidate is no longer available.")
    event_id = _shared_correction_id(row[1], parent_id) if row[1] else f"prefevt_{uuid.uuid4().hex}"
    claim_favorite(conn, candidate_id, row[0], event_id, now)
    return event_id


def remove_linked_favorite(conn: sqlite3.Connection, candidate_id: str, event_id: str) -> bool:
    """Remove a proven favorite only after its last active claim ends."""
    row = conn.execute("SELECT favorite_id FROM favorite_gifs WHERE candidate_id=?", (candidate_id,)).fetchone()
    if row is None:
        return False
    # A random historical favorite ID never grants deletion rights. A newer
    # correction can either follow a known owner or explicitly share its row.
    owners: set[str] = set()
    active: set[str] = set()
    for eid, kind, rating, parent, undone in conn.execute(
        """SELECT event_id,event_kind,rating,supersedes_event_id,undone_at FROM preference_events
           WHERE target_type='candidate_gif' AND target_id=? ORDER BY rowid""",
        (candidate_id,),
    ):
        active.discard(parent)
        if rating in ("like", "favorite") and _favorite_id(eid) == row[0]:
            owners.add(eid)
        elif owners and kind == "correction" and rating == "favorite" and parent:
            if parent in owners or eid == _shared_correction_id(row[0], parent):
                owners.add(eid)
            # A later favorite without a proven link can block deletion,
            # but only a member of owners may authorize it.
        else:
            continue
        if undone is None:
            active.add(eid)
    if event_id not in owners or active:
        return False
    removed = conn.execute(
        "DELETE FROM favorite_gifs WHERE candidate_id=? AND favorite_id=?", (candidate_id, row[0]),
    )
    if removed.rowcount != 1:
        raise sqlite3.IntegrityError("Favorite was not removed")
    return True
