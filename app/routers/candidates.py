"""P1-4 / P3-6: Candidate feedback, review queue, pairwise, correction, and explanation API."""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger(__name__)

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.db import get_connection
from app.services.candidate_identity import (
    DuplicateReviewIndex,
    best_row_for_keys,
    build_clip_identity_index,
    fetch_clip_identity_rows,
    identity_keys_for_file,
    inherited_status,
    primary_identity_key,
)
from app.services.preference_events import (
    PairwiseConflict, PreferenceEventService, ReviewConflict, ReviewResult, UndoneEventConflict,
)
from app.services.favorites import FavoriteConflict, FavoriteService
from app.services.gif_naming import parse_clip_filename
from app.services.active_review import (
    ReviewItemUnavailable, explain_candidate, select_review_queue,
)


router = APIRouter(prefix="/api/candidates", tags=["candidates"])

_LIST_STATUS_PATTERN = r"^(all|candidate|favorited|liked|disliked|neutral|promoted|rejected|archived)$"
_CLIP_SUFFIXES = {".gif", ".webp"}


class FeedbackRequest(BaseModel):
    rating: str = Field(..., pattern=r"^(like|neutral|dislike|quality_reject|skip)$")
    note: str | None = None
    expected_artifact_path: str | None = None
    idempotency_key: str | None = Field(None, min_length=1, max_length=128)


class UndoRequest(BaseModel):
    idempotency_key: str | None = Field(None, min_length=1, max_length=128)


def _resolve_user_folder(folder: str) -> Path:
    path = Path(os.path.expanduser(folder))
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve(strict=False)
    if not path.exists() or not path.is_dir():
        raise HTTPException(status_code=400, detail=f"Folder does not exist: {folder}")
    return path


def _resolve_artifact_path(
    path_value: str | None, *, parent_cache: dict[Path, Path] | None = None,
) -> Path | None:
    if not path_value:
        return None
    path = Path(path_value)
    if not path.is_absolute():
        path = Path.cwd() / path
    if parent_cache is not None:
        # Resolve shared parent directories once per scan, but retain full
        # resolution for leaf symlinks/reparse points (including broken links).
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        except OSError:
            return path.resolve(strict=False)
        if info is not None and (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            return path.resolve(strict=False)
        parent = path.parent
        if parent not in parent_cache:
            parent_cache[parent] = parent.resolve(strict=False)
        return parent_cache[parent] / path.name
    return path.resolve(strict=False)


def _is_relative_to(path: Path, folder: Path) -> bool:
    try:
        path.relative_to(folder)
        return True
    except ValueError:
        return False


def _path_display(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _iter_gif_files(folder: Path, *, recursive: bool) -> list[Path]:
    if recursive:
        candidates = folder.rglob("*")
    else:
        candidates = folder.iterdir()
    return sorted(
        (
            path.resolve(strict=False)
            for path in candidates
            if path.suffix.lower() in _CLIP_SUFFIXES and path.is_file()
        ),
        key=lambda p: str(p).lower(),
    )


def _folder_info(folders: dict[Path, dict], root: Path, folder: Path) -> dict:
    return folders.setdefault(
        folder,
        {
            "folder": str(folder),
            "relative_folder": "."
            if folder == root
            else folder.relative_to(root).as_posix(),
            "count": 0,
            "missing_count": 0,
            "unmaterialized_count": 0,
            "status_counts": {},
        },
    )


def _add_folder_count(
    folders: dict[Path, dict],
    root: Path,
    folder: Path,
    *,
    status: str,
    missing: bool = False,
    unmaterialized: bool = False,
) -> None:
    info = _folder_info(folders, root, folder)
    info["count"] += 1
    info["status_counts"][status] = info["status_counts"].get(status, 0) + 1
    if missing:
        info["missing_count"] += 1
    if unmaterialized:
        info["unmaterialized_count"] += 1


def _parse_clip_times(path: Path) -> tuple[float, float]:
    return parse_clip_filename(path)


def _clip_identity_index(conn) -> dict:
    return build_clip_identity_index(fetch_clip_identity_rows(conn))


def _apply_shadow_folder_counts(folders: dict[Path, dict], duplicates: DuplicateReviewIndex) -> None:
    for folder_path, info in folders.items():
        shadow = duplicates.shadow_status(folder_path)
        if not shadow:
            continue
        candidate_count = info["status_counts"].pop("candidate", 0)
        if candidate_count:
            info["status_counts"][shadow] = info["status_counts"].get(shadow, 0) + candidate_count
        info["unmaterialized_count"] = 0
        info["duplicate_of_rated"] = True


def _hide_missing_only_candidate_folders(folders: dict[Path, dict]) -> None:
    """Drop leftover candidate counts when every GIF in the folder is gone.

    Qualification undo restores those rows to ``candidate`` so they do not
    block profile builds, but Folder to Review should not reload scored
    videos as a gallery of missing files.
    """
    for info in folders.values():
        if info.get("unmaterialized_count"):
            continue
        missing = info.get("missing_count") or 0
        if missing <= 0 or missing < info.get("count", 0):
            continue
        info["status_counts"].pop("candidate", None)
        info["missing_only"] = True


def _row_status_payload(row, status: str, artifact_path: Path | None = None) -> dict:
    payload = _row_payload(row)
    payload["status"] = status
    if artifact_path is not None:
        display = _path_display(Path(artifact_path))
        payload["artifact_path"] = display
        payload["preview_path"] = display
        payload["display_path"] = display
    return payload


def _materialize_filesystem_candidates_for_folder(
    conn,
    folder: Path,
    identity_index: dict | None = None,
) -> int:
    """Create candidate rows for GIFs in the exact selected folder only.

    Folder import only registers paths. It does not embed vectors: there is
    no VLM caption yet. Vectors are written later by enrich_library_candidates
    or CandidateService (pipeline materialize / adaptive import). Scoring
    feedback also best-effort upserts when semantic text already exists.
    Skip GIFs that are already in the library under another export path.
    """
    existing_paths: set[Path] = set()
    if identity_index is None:
        identity_index = _clip_identity_index(conn)
    for row in _candidate_rows(conn, status="all", folder=folder):
        artifact_path = _resolve_artifact_path(row["artifact_path"])
        if artifact_path is not None and artifact_path.parent == folder:
            existing_paths.add(artifact_path)

    created = 0
    now = datetime.now(timezone.utc).isoformat()
    for gif_path in _iter_gif_files(folder, recursive=False):
        if gif_path in existing_paths:
            continue
        if best_row_for_keys(identity_index, identity_keys_for_file(gif_path)) is not None:
            continue

        artifact_path = _path_display(gif_path)
        digest = hashlib.sha256(str(gif_path).encode("utf-8")).hexdigest()
        candidate_id = f"cand_fs_{digest}"
        start_sec, end_sec = _parse_clip_times(gif_path)
        source_name = gif_path.name.split("@@@", 1)[0] if "@@@" in gif_path.name else gif_path.parent.name
        source_video_path = str(gif_path.parent / source_name)
        source_video_sha256 = hashlib.sha256(
            str(gif_path.parent).encode("utf-8")
        ).hexdigest()

        cursor = conn.execute(
            """INSERT OR IGNORE INTO candidate_gifs
               (candidate_id, source_run_id, source_run_candidate_id,
                source_video_sha256, source_video_path, start_sec, end_sec,
                artifact_path, preview_path,
                vlm_summary_json, tags_json, scenario_keys_json,
                base_rag_similarity, final_score, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                candidate_id,
                "filesystem-folder-import",
                digest,
                source_video_sha256,
                source_video_path,
                start_sec,
                end_sec,
                artifact_path,
                artifact_path,
                "{}",
                "[]",
                "[]",
                None,
                None,
                "candidate",
                now,
                now,
            ),
        )
        if cursor.rowcount > 0:
            created += cursor.rowcount
            try:
                conn.execute(
                    "DELETE FROM candidate_search_fts WHERE candidate_id = ?",
                    (candidate_id,),
                )
                conn.execute(
                    """INSERT INTO candidate_search_fts
                       (candidate_id, summary, tags, source_path)
                       VALUES (?, ?, ?, ?)""",
                    (candidate_id, "", "", artifact_path),
                )
            except Exception as exc:
                logger.warning(
                    "Failed to sync imported candidate %s to FTS: %s",
                    candidate_id,
                    exc,
                )

    if created:
        conn.commit()
    return created


def _row_payload(row) -> dict:
    return {
        "candidate_id": row["candidate_id"],
        "source_run_id": row["source_run_id"],
        "source_run_candidate_id": row["source_run_candidate_id"],
        "start_sec": row["start_sec"],
        "end_sec": row["end_sec"],
        "artifact_path": row["artifact_path"],
        "preview_path": row["preview_path"],
        "display_path": row["display_path"],
        "status": row["status"],
        "base_rag_similarity": row["base_rag_similarity"],
        "final_score": row["final_score"],
    }


def _folder_artifact_prefixes(folder: Path | None) -> list[str]:
    """Return DB path prefixes for a selected folder.

    Older candidate rows use paths relative to the process working directory,
    while newer rows may contain absolute paths. Include both forms and both
    Windows/POSIX separators so the SQL narrowing remains backward compatible.
    """
    if folder is None:
        return []

    folder = Path(folder).resolve(strict=False)
    bases = [str(folder)]
    try:
        relative = folder.relative_to(Path.cwd())
    except ValueError:
        relative = None
    if relative is not None and str(relative) not in ("", "."):
        bases.append(str(relative))

    prefixes: list[str] = []
    for base in bases:
        normalized = base.replace("/", "\\").rstrip("\\")
        for separator in ("\\", "/"):
            prefix = f"{normalized}{separator}%"
            if prefix not in prefixes:
                prefixes.append(prefix)
    return prefixes


def _candidate_rows(conn, *, status: str, folder: Path | None = None):
    where_parts: list[str] = []
    params: list[object] = []
    if status == "candidate":
        where_parts.append("c.status=?")
        params.append(status)
        where_parts.append("fg.candidate_id IS NULL")
    elif status == "favorited":
        where_parts.append("fg.candidate_id IS NOT NULL")
    elif status != "all":
        where_parts.append("c.status=?")
        params.append(status)

    folder_prefixes = _folder_artifact_prefixes(folder)
    if folder_prefixes:
        where_parts.append(
            "(" + " OR ".join("c.artifact_path LIKE ?" for _ in folder_prefixes) + ")"
        )
        params.extend(folder_prefixes)

    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    return conn.execute(
        f"""
        SELECT c.candidate_id, c.source_run_id, c.source_run_candidate_id,
               c.start_sec, c.end_sec, c.artifact_path, c.preview_path,
               COALESCE(c.preview_path, c.artifact_path) AS display_path,
               CASE WHEN fg.candidate_id IS NOT NULL THEN 'favorited' ELSE c.status END AS status,
               c.base_rag_similarity, c.final_score, c.created_at
        FROM candidate_gifs c
        LEFT JOIN favorite_gifs fg ON fg.candidate_id = c.candidate_id
        {where_sql}
        ORDER BY c.created_at DESC
        """,
        params,
    ).fetchall()


def _folder_for_row(row, root: Path) -> Path | None:
    artifact_path = _resolve_artifact_path(row["artifact_path"])
    if artifact_path is None:
        return None
    parent = artifact_path.parent
    if not _is_relative_to(parent, root):
        return None
    return parent


@router.get("/folders")
def list_candidate_folders(
    root: str = Query(..., min_length=1),
    status: str = Query("all", pattern=_LIST_STATUS_PATTERN),
):
    """List recursive subfolders under root that have candidate GIF rows or GIF files."""
    root_path = _resolve_user_folder(root)
    conn = get_connection()
    identity_rows = fetch_clip_identity_rows(conn)
    identity_index = build_clip_identity_index(identity_rows)
    duplicates = DuplicateReviewIndex(identity_rows)
    rows = _candidate_rows(conn, status=status, folder=root_path)

    folders: dict[Path, dict] = {}
    known_artifact_paths: set[Path] = set()
    # A scan used to resolve each DB path three times. On Windows, especially
    # for missing exports, resolve walks the filesystem and dominates latency.
    # Keep this request-local so later scans observe moves and junction changes.
    resolved_paths: dict[str | None, Path | None] = {}
    resolved_parents: dict[Path, Path] = {}
    counted: set[tuple[Path, str]] = set()
    known_rows = (
        rows if status == "all"
        else _candidate_rows(conn, status="all", folder=root_path)
    )
    for known_row in known_rows:
        path_value = known_row["artifact_path"]
        if path_value not in resolved_paths:
            resolved_paths[path_value] = _resolve_artifact_path(
                path_value, parent_cache=resolved_parents,
            )
        artifact_path = resolved_paths[path_value]
        if artifact_path is not None:
            known_artifact_paths.add(artifact_path)
    for row in rows:
        artifact_path = resolved_paths[row["artifact_path"]]
        if artifact_path is None or not _is_relative_to(artifact_path.parent, root_path):
            continue
        folder = artifact_path.parent
        ident = primary_identity_key(row["artifact_path"], row["start_sec"], row["end_sec"])
        counted_key = (folder, ident)
        if counted_key in counted:
            continue
        counted.add(counted_key)
        row_status = inherited_status(
            identity_index,
            artifact_path=row["artifact_path"],
            start_sec=row["start_sec"],
            end_sec=row["end_sec"],
            local_status=row["status"],
        )
        _add_folder_count(
            folders,
            root_path,
            folder,
            status=row_status,
            missing=artifact_path is None or not artifact_path.exists(),
        )

    if status in {"all", "candidate"}:
        for gif_path in _iter_gif_files(root_path, recursive=True):
            if gif_path in known_artifact_paths:
                continue
            ident = primary_identity_key(
                str(gif_path), *_parse_clip_times(gif_path)
            )
            counted_key = (gif_path.parent, ident)
            if counted_key in counted:
                continue
            counted.add(counted_key)
            twin = best_row_for_keys(identity_index, identity_keys_for_file(gif_path))
            if twin is not None:
                _add_folder_count(
                    folders,
                    root_path,
                    gif_path.parent,
                    status=twin["status"],
                )
                continue
            _add_folder_count(
                folders,
                root_path,
                gif_path.parent,
                status="candidate",
                unmaterialized=True,
            )

    _apply_shadow_folder_counts(folders, duplicates)
    _hide_missing_only_candidate_folders(folders)

    sorted_folders = sorted(
        folders.values(),
        key=lambda f: (f["relative_folder"].count("/"), f["relative_folder"].lower()),
    )
    return {
        "root": str(root_path),
        "folders": sorted_folders,
    }


@router.get("")
def list_candidates(
    status: str = Query("candidate", pattern=_LIST_STATUS_PATTERN),
    limit: int = Query(24, ge=0, le=100),
    offset: int = Query(0, ge=0),
    folder: str | None = None,
):
    """List filtered GIFs; limit=0 loads an entire selected folder."""
    if limit == 0 and (not folder or offset != 0):
        raise HTTPException(
            status_code=422,
            detail="Loading all candidates requires a folder and offset=0.",
        )
    conn = get_connection()

    if folder:
        folder_path = _resolve_user_folder(folder)
        identity_rows = fetch_clip_identity_rows(conn)
        identity_index = build_clip_identity_index(identity_rows)
        created = _materialize_filesystem_candidates_for_folder(
            conn, folder_path, identity_index=identity_index
        )
        if created:
            identity_rows = fetch_clip_identity_rows(conn)
            identity_index = build_clip_identity_index(identity_rows)
        duplicates = DuplicateReviewIndex(identity_rows)
        shadow_status = duplicates.shadow_status(folder_path)
        rows: list[tuple[object, Path, str]] = []
        status_counts: dict[str, int] = {}
        moved_errors: list[dict] = []
        seen_identities: set[str] = set()
        local_gifs = {
            path.name.casefold(): path
            for path in _iter_gif_files(folder_path, recursive=False)
        }

        def _accept_row(row, artifact_path: Path, row_status: str) -> None:
            ident = primary_identity_key(
                row["artifact_path"], row["start_sec"], row["end_sec"]
            )
            if ident in seen_identities:
                return
            seen_identities.add(ident)
            try:
                artifact_path.stat()
            except (OSError, ValueError):
                moved_errors.append(
                    {
                        "candidate_id": row["candidate_id"],
                        "artifact_path": row["artifact_path"],
                        "expected_folder": str(folder_path),
                    }
                )
                return
            status_counts[row_status] = status_counts.get(row_status, 0) + 1
            if status == "all" or row_status == status:
                rows.append((row, artifact_path, row_status))

        for row in _candidate_rows(conn, status="all", folder=folder_path):
            row_folder = _folder_for_row(row, folder_path)
            if row_folder != folder_path:
                continue

            artifact_path = _resolve_artifact_path(row["artifact_path"])
            if artifact_path is None or not artifact_path.exists():
                artifact_path = local_gifs.get(Path(row["artifact_path"] or "").name.casefold())
            if artifact_path is None:
                moved_errors.append(
                    {
                        "candidate_id": row["candidate_id"],
                        "artifact_path": row["artifact_path"],
                        "expected_folder": str(folder_path),
                    }
                )
                continue
            row_status = inherited_status(
                identity_index,
                artifact_path=row["artifact_path"],
                start_sec=row["start_sec"],
                end_sec=row["end_sec"],
                local_status=row["status"],
            )
            if shadow_status and row_status == "candidate":
                row_status = shadow_status
            _accept_row(row, artifact_path, row_status)

        for gif_path in _iter_gif_files(folder_path, recursive=False):
            ident = primary_identity_key(
                str(gif_path), *_parse_clip_times(gif_path)
            )
            if ident in seen_identities:
                continue
            twin = best_row_for_keys(identity_index, identity_keys_for_file(gif_path))
            if twin is None:
                continue
            twin_status = twin["status"]
            if shadow_status and twin_status == "candidate":
                twin_status = shadow_status
            _accept_row(twin, gif_path, twin_status)

        if moved_errors:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "candidate_path_changed_or_missing",
                    "message": (
                        "Candidate GIF paths must stay in their original folder "
                        "and exist on disk before they can be reviewed."
                    ),
                    "items": moved_errors[:20],
                    "count": len(moved_errors),
                },
            )

        # Use numeric source-video times, including imported legacy names.
        # Sort the full filtered set so page boundaries preserve time order.
        rows.sort(
            key=lambda item: (
                float(item[0]["start_sec"] or 0),
                float(item[0]["end_sec"] or 0),
                os.path.normcase(str(item[1])).lower(),
                item[0]["candidate_id"],
            )
        )
        total = len(rows)
        page_rows = rows if limit == 0 else rows[offset : offset + limit]
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(page_rows) < total,
            "status_counts": status_counts,
            "folder": str(folder_path),
            "candidates": [
                _row_status_payload(item[0], item[2], item[1]) for item in page_rows
            ],
        }

    all_rows = _candidate_rows(conn, status="all")
    status_counts: dict[str, int] = {}
    for row in all_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
    filtered_rows = [
        row for row in all_rows
        if status == "all" or row["status"] == status
    ]
    total = len(filtered_rows)
    rows = filtered_rows[offset : offset + limit]

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(rows) < total,
        "status_counts": status_counts,
        "candidates": [_row_payload(r) for r in rows],
    }


class FeedbackResponse(BaseModel):
    event_id: str
    candidate_id: str
    rating: str
    status: str


class FavoriteRequest(BaseModel):
    expected_artifact_path: str | None = None
    idempotency_key: str | None = Field(None, min_length=1, max_length=128)


class FavoriteResponse(BaseModel):
    candidate_id: str
    status: str
    full_path: str


def _validate_feedback_artifact(stored_path: str | None, expected: str | None) -> str:
    artifact_path = _resolve_artifact_path(stored_path)
    if artifact_path is None or not artifact_path.is_file():
        raise HTTPException(
            status_code=409,
            detail={
                "error": "candidate_path_changed_or_missing",
                "message": "Candidate GIF location changed or the file is missing.",
                "artifact_path": stored_path,
            },
        )

    if expected:
        expected_path = _resolve_artifact_path(expected)
        if expected_path != artifact_path:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "candidate_path_changed",
                    "message": "Candidate GIF path changed after it was loaded.",
                    "expected_artifact_path": _path_display(expected_path)
                    if expected_path
                    else expected,
                    "artifact_path": stored_path,
                },
            )
    return str(artifact_path)


def _review_conflict(exc: ReviewConflict) -> HTTPException:
    return HTTPException(
        status_code=409, detail={"error": "idempotency_conflict", "message": str(exc)},
    )


@router.post("/{candidate_id}/feedback", response_model=FeedbackResponse)
def submit_feedback(
    candidate_id: str, body: FeedbackRequest, response: Response = None,  # type: ignore[assignment]
):
    """Retry with the same optional key and payload to receive the original rating result."""
    try:
        result = PreferenceEventService(get_connection()).record_candidate_feedback(
            candidate_id, body.rating,  # type: ignore[arg-type]
            note=body.note, expected_artifact_path=body.expected_artifact_path,
            validate_artifact=_validate_feedback_artifact, idempotency_key=body.idempotency_key,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflict as exc:
        raise _review_conflict(exc) from exc
    if result.replayed and response is not None:
        response.headers["Idempotency-Replayed"] = "true"
    return FeedbackResponse.model_validate(result)


def _favorite_headers(response: Response | None, result: ReviewResult, service: FavoriteService) -> None:
    """Expose a verified shortcut without changing the committed review response."""
    if response is None:
        return
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    candidate_id = result.get("candidate_id")
    if not candidate_id:
        return
    favorite_id = result.get("favorite_id")
    try:
        if result["status"] == "undone":
            # An ordinary vote on this candidate may leave its favorite intact.
            favorite_id = service.current_id(candidate_id) or ""
        elif not favorite_id or (result.replayed and favorite_id != service.current_id(candidate_id)):
            # A legacy receipt, an undo or a new favorite cannot prove the old identity.
            return
    except sqlite3.Error:
        logger.warning("Could not verify favorite after committed review", exc_info=True)
        return
    response.headers["X-GifAgent-Favorite-Id"] = quote(favorite_id, safe="")


@router.post("/{candidate_id}/favorite", response_model=FavoriteResponse)
def favorite_candidate(
    candidate_id: str, body: FavoriteRequest, response: Response = None,  # type: ignore[assignment]
):
    """Commit the favorite and its like together, or replay the original response."""
    service = FavoriteService(get_connection())
    try:
        result = service.review(
            candidate_id, expected_artifact_path=body.expected_artifact_path,
            validate_artifact=_validate_feedback_artifact, idempotency_key=body.idempotency_key,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflict as exc:
        raise _review_conflict(exc) from exc
    except FavoriteConflict as exc:
        raise HTTPException(
            status_code=409, detail={"error": "favorite_path_conflict", "message": str(exc)},
        ) from exc
    _favorite_headers(response, result, service)
    return FavoriteResponse.model_validate(result)


@router.post("/undo-last")
def undo_last_action(
    body: UndoRequest | None = None, response: Response = None,  # type: ignore[assignment]
):
    """Undo the newest active review once per supplied key, including an empty undo."""
    conn = get_connection()
    try:
        result = PreferenceEventService(conn).undo_last_candidate_action(
            idempotency_key=body.idempotency_key if body else None,
        )
    except ReviewConflict as exc:
        raise _review_conflict(exc) from exc
    _favorite_headers(response, result, FavoriteService(conn))
    return dict(result)


# ── Phase 3 Task 6: Active review queue, pairwise, correction, explanation ──


class PairwiseRequest(BaseModel):
    winner_id: str
    loser_id: str
    idempotency_key: str | None = Field(None, min_length=1, max_length=128)


class CorrectionRequest(BaseModel):
    replacement_rating: str = Field(
        ...,
        pattern=r"^(like|dislike|neutral|skip|quality_reject|favorite)$",
    )
    reason: str = Field(..., min_length=1)


@router.get("/review-queue")
def get_review_queue(
    limit: int = Query(24, ge=1, le=100),
    seed: int = Query(42, ge=0),
):
    """Return a priority-ordered review queue of candidate GIFs.

    Each item exposes ``reason`` and ``reason_detail`` (Chinese) explaining
    why it was selected — exploit, uncertain, or explore.
    """
    queue = select_review_queue(get_connection(), limit=limit, seed=seed)

    return {
        "queue": [
            {
                "candidate_id": item.candidate_id,
                "reason": item.reason,
                "reason_detail": item.reason_detail,
                "score": round(item.score, 6),
            }
            for item in queue
        ],
        "total": len(queue),
        "limit": limit,
    }


@router.post("/pairwise")
def pairwise(body: PairwiseRequest):
    """Record a pairwise comparison between two candidates.

    The winner receives a ``like`` event and the loser receives a ``dislike``
    event, both annotated with the pairwise context. Reuse the same optional
    idempotency key only when retrying the same comparison.
    """
    service = PreferenceEventService(get_connection())
    try:
        winner, loser = service.record_pairwise(
            body.winner_id, body.loser_id, idempotency_key=body.idempotency_key,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PairwiseConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"winner_event_id": winner, "loser_event_id": loser}


@router.post("/events/{event_id}/correct")
def correct_event(event_id: str, body: CorrectionRequest):
    """Correct (supersede) a previous feedback event.

    Creates a new ``correction``-kind event that points back to the original
    via ``supersedes_event_id``.
    """
    conn = get_connection()

    # Verify original event exists.
    original = conn.execute(
        "SELECT event_id FROM preference_events WHERE event_id=?",
        (event_id,),
    ).fetchone()
    if original is None:
        raise HTTPException(
            status_code=404,
            detail=f"Preference event {event_id} not found",
        )

    service = PreferenceEventService(conn)
    try:
        correction = service.correct_feedback(
            event_id=event_id,
            replacement=body.replacement_rating,  # type: ignore[arg-type]
            reason=body.reason,
        )
    except UndoneEventConflict as exc:
        raise HTTPException(
            status_code=409, detail={"error": "event_undone", "message": str(exc)},
        ) from exc
    except FavoriteConflict as exc:
        raise HTTPException(
            status_code=409, detail={"error": "favorite_path_conflict", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        "event_id": correction.event_id,
        "target_type": correction.target_type,
        "target_id": correction.target_id,
        "rating": correction.rating,
        "event_kind": correction.event_kind,
        "supersedes_event_id": correction.supersedes_event_id,
        "created_at": correction.created_at,
    }


@router.get("/{candidate_id}/explanation")
def get_explanation(candidate_id: str):
    """Return an explainable ranking breakdown for a candidate.

    Includes base quality, positive/negative similarity, nearest positive
    example IDs (five or fewer), and the active preference profile version.
    """
    try:
        return explain_candidate(get_connection(), candidate_id)
    except ReviewItemUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
