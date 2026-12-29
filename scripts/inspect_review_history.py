"""Aggregate-only review audit. Run with -B -m scripts.inspect_review_history --db FILE."""
from __future__ import annotations

import argparse
import json
import ntpath
from pathlib import Path
import posixpath
import sqlite3
from typing import Any

from app.services.favorites import _favorite_id
from scripts.offline_database import Blocked, readonly_database, require_tables


_COLUMNS = {
    "candidate_gifs": "candidate_id artifact_path",
    "favorite_gifs": "candidate_id favorite_id full_path",
    "preference_events": "target_id target_type event_id created_at rating",
}
_CORRECTION_COLUMNS = {"event_kind", "supersedes_event_id"}
# _migrate_preference_events copies these fields. The application adds
# previous_status, undone_at and undone_reason separately if absent.
_LEGACY_COPY_COLUMNS = {"source_video_sha256", "scenario_keys_json", "corrected_tags_json", "note"}


def _path_key(value: object) -> str | None:
    """Compare only unambiguous absolute path text. Never resolve catalog paths."""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        return None
    drive, tail = ntpath.splitdrive(value)
    if len(drive) == 2 and drive[1] == ":" and tail.startswith(("/", "\\")):
        return ntpath.normcase(ntpath.normpath(value))
    if not drive and value.startswith("/") and not value.startswith("//"):
        return posixpath.normpath(value)
    return None


def _favorites(db: sqlite3.Connection, *, legacy: bool = False) -> tuple[dict[str, str], dict[str, int]]:
    ids: dict[str, str] = {}
    counts = dict(rows=0, missing_candidate=0, path_equal=0, path_differs=0, path_unknown=0)
    for fid, cid, stored, candidate, path in db.execute(
        "SELECT f.favorite_id,f.candidate_id,f.full_path,c.candidate_id,c.artifact_path "
        "FROM favorite_gifs f LEFT JOIN candidate_gifs c ON c.candidate_id=f.candidate_id"
    ):
        if not legacy:
            if not isinstance(cid, str) or not cid or cid in ids or not isinstance(fid, str):
                raise Blocked("ambiguous_favorite_identity")
            ids[cid] = fid
        counts["rows"] += 1
        if candidate is None:
            counts["missing_candidate"] += 1
            continue
        left, right = _path_key(stored), _path_key(path)
        if left is None or right is None:
            counts["path_unknown"] += 1
        else:
            counts["path_equal" if left == right else "path_differs"] += 1
    return ids, counts


def _latest(db: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    # Match preference_events._EFFECTIVE_EVENT_SQL. Apply the rating filter
    # only AFTER selecting the latest event, including neutral, skip, etc.
    latest: dict[str, sqlite3.Row] = {}
    for row in db.execute(
        """SELECT target_id,event_id,created_at,rating,event_kind
           FROM preference_events WHERE target_type='candidate_gif' AND undone_at IS NULL
             AND event_id NOT IN (SELECT supersedes_event_id FROM preference_events
                                  WHERE supersedes_event_id IS NOT NULL)
           ORDER BY created_at,event_id"""
    ):
        if row["event_kind"] not in ("feedback", "correction") or not all(
            isinstance(row[key], str) and row[key] for key in ("target_id", "event_id", "created_at")
        ):
            raise Blocked("unsupported_event_identity")
        latest[row["target_id"]] = row
    return latest


def _adjacent_hints(
    db: sqlite3.Connection, favorites: dict[str, str], latest: dict[str, sqlite3.Row],
) -> dict[str, int]:
    """Observe a historical shape. No action identity is inferred from a note."""
    counts = dict(adjacent=0, one_undone=0, superseded=0, later_effective=0,
                  latest_favorite_without_row=0, other=0)
    superseded = {row[0] for row in db.execute(
        "SELECT supersedes_event_id FROM preference_events WHERE supersedes_event_id IS NOT NULL"
    )}
    # A rowid join prevents skipping intervening media or other candidates.
    for pair in db.execute(
        """SELECT a.target_id,a.event_id AS first_id,b.event_id AS second_id,
                  a.created_at AS first_time,b.created_at AS second_time,
                  a.undone_at IS NOT NULL AS first_undone,b.undone_at IS NOT NULL AS second_undone
           FROM preference_events a JOIN preference_events b ON b.rowid=a.rowid+1
           WHERE a.target_type='candidate_gif' AND b.target_type='candidate_gif'
             AND a.target_id=b.target_id AND a.source_video_sha256=b.source_video_sha256
             AND a.source_video_sha256<>''
             AND a.event_kind='feedback' AND b.event_kind='feedback'
             AND a.supersedes_event_id IS NULL AND b.supersedes_event_id IS NULL
             AND a.rating='favorite' AND a.note IS NULL AND b.rating='like' AND b.note='favorite'"""
    ):
        cid = pair["target_id"]
        first, second = pair["first_id"], pair["second_id"]
        if cid in favorites and favorites[cid] in (_favorite_id(first), _favorite_id(second)):
            continue  # A surviving, explicitly linked favorite is not a legacy hint.
        counts["adjacent"] += 1
        if pair["first_undone"] == pair["second_undone"]:
            continue
        counts["one_undone"] += 1
        current = latest.get(cid)
        if first in superseded or second in superseded:
            counts["superseded"] += 1
        elif current and (current["created_at"], current["event_id"]) > max(
            (pair["first_time"], first), (pair["second_time"], second)
        ):
            counts["later_effective"] += 1
        elif current and current["event_id"] == first and cid not in favorites:
            counts["latest_favorite_without_row"] += 1
        else:
            counts["other"] += 1
    return counts


def _legacy_report(db: sqlite3.Connection, columns: set[str]) -> dict[str, Any]:
    """Check every historical reference before migration, including undone votes."""
    if not _LEGACY_COPY_COLUMNS <= columns:
        raise Blocked("missing_columns_preference_events")
    _, rows = _favorites(db, legacy=True)
    totals = db.execute(
        """SELECT count(*) AS event_rows,
                  count(CASE WHEN target_type='candidate_gif' THEN 1 END) AS candidate_events,
                  count(CASE WHEN event_id IS NULL THEN 1 END) AS null_event_ids,
                  (SELECT count(*) FROM candidate_gifs WHERE candidate_id IS NULL) AS null_candidate_ids,
                  (SELECT count(*) FROM favorite_gifs WHERE favorite_id IS NULL) AS null_favorite_ids
           FROM preference_events"""
    ).fetchone()
    return {
        "inspection": "partial", "scope": "database_only", "favorites": rows,
        "migration": {"layout": "legacy", **totals, **_missing_references(db, columns)},
        "latest_favorite_without_row": None, "adjacent_hints": None,
    }


def _missing_references(db: sqlite3.Connection, columns: set[str]) -> dict[str, int | None]:
    """Include superseded and undone feedback, regardless of the current rating."""
    # One NULL candidate primary key would hide unrelated orphans with NOT IN.
    # Missing undo metadata is unknown, even though a future migration could
    # create the column with NULL values.
    undone = "count(e.undone_at)" if "undone_at" in columns else "NULL"
    orphans = db.execute(
        f"""SELECT count(*) AS missing_candidate_events,
                   count(DISTINCT e.target_id) AS missing_candidates,
                   {undone} AS undone_missing_candidate_events
            FROM preference_events e WHERE e.target_type='candidate_gif'
              AND NOT EXISTS (SELECT 1 FROM candidate_gifs c WHERE c.candidate_id=e.target_id)"""
    ).fetchone()
    return dict(orphans)


def _audit(db: sqlite3.Connection) -> dict[str, Any]:
    columns = require_tables(db, _COLUMNS, functions=frozenset({"count"}))["preference_events"]
    if not columns.intersection(_CORRECTION_COLUMNS):
        return _legacy_report(db, columns)
    if not (_CORRECTION_COLUMNS | {"undone_at"}) <= columns:
        raise Blocked("missing_columns_preference_events")
    favorites, rows = _favorites(db)
    latest = _latest(db)
    missing = {"feedback": 0, "correction": 0}
    for cid, row in latest.items():
        if row["rating"] == "favorite" and cid not in favorites:
            missing[row["event_kind"]] += 1

    supported = {"source_video_sha256", "note"} <= columns and "rowid" not in {
        name.lower() for name in columns
    }
    hints = _adjacent_hints(db, favorites, latest) if supported else None
    return {
        "inspection": "complete" if supported else "partial",
        "scope": "database_only", "favorites": rows,
        "candidate_references": _missing_references(db, columns),
        "latest_favorite_without_row": missing, "adjacent_hints": hints,
    }


def inspect_database(path: Path) -> dict[str, Any]:
    try:
        with readonly_database(path) as db:
            result = _audit(db)
        return result
    except Blocked as exc:
        reason = str(exc)
    except OSError:
        reason = "missing_locked_or_unreadable"
    except (sqlite3.Error, KeyError, TypeError, ValueError, OverflowError):
        reason = "unreadable_or_inconsistent_database"
    return {"inspection": "blocked", "reason": reason}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True, help="Explicit offline library database file")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args(argv)
    report = inspect_database(args.db)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print("Database counts only. Treat adjacent events as unconfirmed hints.")
        for label, values in report.items():
            print(label, "unsupported" if values is None else values)
    return 0 if report["inspection"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
