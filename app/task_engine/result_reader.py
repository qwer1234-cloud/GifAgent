"""Durable result and status reads for authorized task jobs.

The reader builds one consistent read view (job, videos, current
materialize stage/generation and snapshot bytes), validates the stored
snapshot bytes, and only afterwards stats the media files.  It performs
no authorization of its own: the service checks the access context and
submission ownership before delegating here.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections import Counter
from typing import Any

from app.task_engine.execution_models import (
    ERROR_DATABASE_BUSY,
    ERROR_INTERNAL_ERROR,
    ERROR_RESULT_INTEGRITY_ERROR,
    ERROR_RESULT_TOO_LARGE,
    ERROR_RESULT_UNAVAILABLE,
    ERROR_STORAGE_INTEGRITY_ERROR,
    ExecutionError,
    JobProgress,
    JobStatusView,
    ResultItem,
    ResultPage,
    StageStatusSummary,
)
from app.task_engine.fingerprints import canonical_hash
from app.task_engine.repository import TaskRepository
from app.task_engine.result_snapshots import (
    MAX_SNAPSHOT_JSON_BYTES,
    validate_materialize_result_document,
    validate_materialize_result_pair,
)

# Per-job cumulative snapshot read limit (metadata bytes, not media).
MAX_JOB_SNAPSHOT_BYTES = 64 * 1024 * 1024

_MATERIALIZE_USABLE_STATUSES = ("succeeded", "needs_attention")
_MATERIALIZE_HIDDEN_STATUSES = (
    "pending",
    "leased",
    "running",
    "retry_wait",
    "cancelled",
)


def _load_snapshot_blobs(
    conn: sqlite3.Connection, stage_id: str, generation: int
) -> sqlite3.Row | None:
    """Load the two validated snapshot blobs (single observable seam).

    Called only AFTER the recorded and actual sizes passed both the
    per-file and the cumulative limits; tests observe this seam to assert
    rejected blobs are never loaded into memory.
    """
    return conn.execute(
        "SELECT result_bytes, manifest_bytes FROM task_result_snapshots "
        "WHERE stage_id=? AND generation=?",
        (stage_id, generation),
    ).fetchone()


class JobResultReader:
    """Reads authorized result pages; internal query helper."""

    def __init__(self, repo: TaskRepository) -> None:
        self._repo = repo

    def read(self, job_id: str, *, limit: int = 20, offset: int = 0) -> ResultPage:
        conn = self._repo.conn
        limit = _clamp_limit(limit)
        offset = max(0, int(offset))

        # One consistent read view: a deferred transaction snapshots the
        # reads; it is closed before any media stat happens.
        if hasattr(conn, "in_transaction") and conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN")
        try:
            job = conn.execute(
                "SELECT status, initialization_state, last_error_json, created_at, "
                "updated_at FROM task_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise ExecutionError(
                    ERROR_STORAGE_INTEGRITY_ERROR, "authorized job row is missing"
                )
            is_strict = job["initialization_state"] != "legacy"
            videos = conn.execute(
                "SELECT video_id FROM task_videos WHERE job_id=? ORDER BY path ASC",
                (job_id,),
            ).fetchall()
            snapshots: dict[str, _VideoSnapshot] = {}
            issues: list[dict[str, Any]] = []
            total_bytes = 0
            for video in videos:
                video_snapshot = _read_video_snapshot(
                    conn,
                    job_id,
                    video["video_id"],
                    strict=is_strict,
                    issues=issues,
                    running_total=[total_bytes],
                )
                total_bytes = running_total_value(video_snapshot, total_bytes)
                if video_snapshot is not None:
                    snapshots[video["video_id"]] = video_snapshot
        finally:
            conn.execute("ROLLBACK")

        # Transaction closed — now stat the media files.
        items: list[ResultItem] = []
        entries: list[tuple[str, float, str, dict[str, Any], str, bool]] = []
        for video_id, video_snapshot in snapshots.items():
            for entry in video_snapshot.entries:
                file_path = str(entry.get("formal_path") or "")
                file_available, stat_issues = _stat_media(
                    file_path, entry.get("size_bytes")
                )
                for issue in stat_issues:
                    issues.append({**issue, "video_id": video_id})
                entries.append(
                    (
                        video_id,
                        float(entry.get("start_ts") or 0.0),
                        str(entry.get("clip_id") or ""),
                        entry,
                        video_snapshot.integrity,
                        file_available,
                    )
                )

        entries.sort(key=lambda e: (e[0], e[1], e[2]))
        total = len(entries)
        page = entries[offset : offset + limit]
        next_offset = offset + limit if offset + limit < total else None
        items = [
            ResultItem(
                video_id=e[0],
                clip_id=e[3].get("clip_id") or "",
                candidate_id=None,
                analysis_record_id=e[3].get("analysis_record_id"),
                start_ts=float(e[3].get("start_ts") or 0.0),
                end_ts=float(e[3].get("end_ts") or 0.0),
                file_path=str(e[3].get("formal_path") or ""),
                sha256=str(e[3].get("sha256") or ""),
                size_bytes=e[3].get("size_bytes"),
                file_available=e[5],
                integrity=e[4],
            )
            for e in page
        ]

        results_complete = (
            job["status"] == "succeeded"
            and job["initialization_state"] == "complete"
            and not issues
            and len(snapshots) == len(videos)
            and len(videos) > 0
        )
        snapshot_id = _result_snapshot_id(snapshots)
        return ResultPage(
            job_id=job_id,
            job_status=job["status"],
            results_complete=results_complete,
            total=total,
            items=tuple(items),
            issues=tuple(issues),
            result_snapshot_id=snapshot_id,
            next_offset=next_offset,
            limit=limit,
            offset=offset,
        )


class _VideoSnapshot:
    """Parsed snapshot of one video's current materialize generation."""

    __slots__ = (
        "video_id",
        "stage_id",
        "generation",
        "status",
        "entries",
        "integrity",
        "bytes_read",
    )

    def __init__(
        self,
        video_id: str,
        stage_id: str,
        generation: int,
        status: str,
        entries: list[dict[str, Any]],
        integrity: str,
        bytes_read: int,
    ) -> None:
        self.video_id = video_id
        self.stage_id = stage_id
        self.generation = generation
        self.status = status
        self.entries = entries
        self.integrity = integrity
        self.bytes_read = bytes_read


def running_total_value(snapshot: _VideoSnapshot | None, current: int) -> int:
    if snapshot is None:
        return current
    return current + snapshot.bytes_read


def _read_video_snapshot(
    conn: sqlite3.Connection,
    job_id: str,
    video_id: str,
    *,
    strict: bool,
    issues: list[dict[str, Any]],
    running_total: list[int],
) -> _VideoSnapshot | None:
    stage_rows = conn.execute(
        "SELECT stage_id, status, result_generation FROM task_stages "
        "WHERE video_id=? AND stage_name='materialize'",
        (video_id,),
    ).fetchall()
    if not stage_rows:
        return None
    # Only one materialize stage per video is supported; multiple stages
    # with undecidable ownership are an integrity error, never resolved
    # by timestamp guessing.
    if len(stage_rows) > 1:
        generations = {int(r["result_generation"] or 0) for r in stage_rows}
        if len(generations) == 1:
            issues.append(
                {
                    "code": ERROR_STORAGE_INTEGRITY_ERROR,
                    "video_id": video_id,
                    "message": "multiple materialize stages share one generation",
                }
            )
            return None
    stage_row = max(stage_rows, key=lambda r: int(r["result_generation"] or 0))
    status = stage_row["status"]
    if status in _MATERIALIZE_HIDDEN_STATUSES:
        # Retry-in-progress or invalidated: old results stay hidden.
        return None
    if status not in _MATERIALIZE_USABLE_STATUSES:
        return None

    generation = int(stage_row["result_generation"] or 0)
    # Two-phase read inside the same transaction: size metadata first
    # (``length()`` never loads the blobs), limits enforced, and only then
    # are the blobs fetched through the observable seam.
    row = conn.execute(
        "SELECT result_sha256, result_size, manifest_sha256, manifest_size, "
        "length(result_bytes) AS result_len, "
        "length(manifest_bytes) AS manifest_len "
        "FROM task_result_snapshots WHERE stage_id=? AND generation=?",
        (stage_row["stage_id"], generation),
    ).fetchone()
    if row is None:
        if strict:
            issues.append(
                {
                    "code": ERROR_RESULT_UNAVAILABLE,
                    "video_id": video_id,
                    "message": "current materialize generation has no persisted "
                    "snapshot",
                }
            )
            return None
        return _read_legacy_artifact_fallback(
            conn, job_id, video_id, stage_row, issues, running_total
        )

    result_size = int(row["result_size"] or 0)
    manifest_size = int(row["manifest_size"] or 0)
    result_len = int(row["result_len"] or 0)
    manifest_len = int(row["manifest_len"] or 0)
    combined = result_size + manifest_size

    # Per-file caps on BOTH the recorded sizes and the actual stored byte
    # lengths — all known before any blob is loaded.
    for label, recorded, actual in (
        ("result snapshot", result_size, result_len),
        ("manifest snapshot", manifest_size, manifest_len),
    ):
        if recorded > MAX_SNAPSHOT_JSON_BYTES or actual > MAX_SNAPSHOT_JSON_BYTES:
            issues.append(
                {
                    "code": ERROR_RESULT_TOO_LARGE,
                    "video_id": video_id,
                    "message": f"stored {label} exceeds the 16 MiB limit",
                }
            )
            return None
    # Cumulative per-job limit, also strictly before any blob is loaded.
    if running_total[0] + combined > MAX_JOB_SNAPSHOT_BYTES:
        issues.append(
            {
                "code": ERROR_RESULT_TOO_LARGE,
                "video_id": video_id,
                "message": "job snapshot read exceeds the 64 MiB cumulative limit",
            }
        )
        return None
    # The recorded sizes must agree with the actual stored byte lengths
    # before anything is loaded.
    if result_len != result_size or manifest_len != manifest_size:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "stored snapshot size does not match its record",
            }
        )
        return None

    blob_row = _load_snapshot_blobs(conn, stage_row["stage_id"], generation)
    if blob_row is None:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "snapshot row disappeared during the read view",
            }
        )
        return None
    blob = bytes(blob_row["result_bytes"])
    manifest_blob = bytes(blob_row["manifest_bytes"] or b"")
    if len(blob) != result_size:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "stored snapshot size does not match its record",
            }
        )
        return None
    if hashlib.sha256(blob).hexdigest() != row["result_sha256"]:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "stored snapshot bytes fail their hash check",
            }
        )
        return None
    if not manifest_blob or len(manifest_blob) != manifest_size:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "stored manifest snapshot size does not match its record",
            }
        )
        return None
    if hashlib.sha256(manifest_blob).hexdigest() != row["manifest_sha256"]:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "stored manifest bytes fail their hash check",
            }
        )
        return None
    try:
        doc = json.loads(blob.decode("utf-8"))
        manifest_doc = json.loads(manifest_blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "stored snapshot is not valid UTF-8 JSON",
            }
        )
        return None
    try:
        # Both documents must validate, including cross-file count
        # consistency; a corrupt manifest is an integrity error, never a
        # silently "verified" result.
        validate_materialize_result_pair(doc, manifest_doc)
    except ExecutionError as exc:
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": exc.message,
            }
        )
        return None
    running_total[0] += combined
    entries = list(doc.get("succeeded") or [])
    integrity = "verified"
    return _VideoSnapshot(
        video_id=video_id,
        stage_id=stage_row["stage_id"],
        generation=generation,
        status=status,
        entries=entries,
        integrity=integrity,
        bytes_read=combined,
    )


def _read_legacy_artifact_fallback(
    conn: sqlite3.Connection,
    job_id: str,
    video_id: str,
    stage_row: sqlite3.Row,
    issues: list[dict[str, Any]],
    running_total: list[int] | None = None,
) -> _VideoSnapshot | None:
    """Legacy jobs only: read the registered result artifact file.

    Strict (tool-submitted) jobs never take this fallback.  A missing
    legacy file is ``RESULT_UNAVAILABLE``; the fallback never upgrades
    authorization and metadata is marked ``legacy_unverified``.
    """
    art = conn.execute(
        "SELECT a.path FROM task_artifacts a JOIN task_stages s "
        "ON a.stage_id = s.stage_id WHERE a.video_id=? AND a.stage_name="
        "'materialize' AND a.artifact_kind='result' AND s.status='succeeded' "
        "ORDER BY a.created_at DESC LIMIT 1",
        (video_id,),
    ).fetchone()
    if art is None:
        issues.append(
            {
                "code": ERROR_RESULT_UNAVAILABLE,
                "video_id": video_id,
                "message": "legacy job has no registered result artifact",
            }
        )
        return None
    # Cumulative per-job limit also applies to legacy file reads, checked
    # via stat before loading.
    try:
        file_size = os.stat(art["path"]).st_size
    except OSError:
        file_size = 0
    if running_total is not None and running_total[0] + file_size > (
        MAX_JOB_SNAPSHOT_BYTES
    ):
        issues.append(
            {
                "code": ERROR_RESULT_TOO_LARGE,
                "video_id": video_id,
                "message": "job snapshot read exceeds the 64 MiB cumulative limit",
            }
        )
        return None
    try:
        with open(art["path"], "rb") as f:
            blob = f.read(MAX_SNAPSHOT_JSON_BYTES + 1)
    except OSError:
        issues.append(
            {
                "code": ERROR_RESULT_UNAVAILABLE,
                "video_id": video_id,
                "message": "legacy result file is missing or unreadable",
            }
        )
        return None
    if len(blob) > MAX_SNAPSHOT_JSON_BYTES:
        issues.append(
            {
                "code": ERROR_RESULT_TOO_LARGE,
                "video_id": video_id,
                "message": "legacy result file exceeds the 16 MiB limit",
            }
        )
        return None
    try:
        doc = json.loads(blob.decode("utf-8"))
        format_version = validate_materialize_result_document(doc)
    except (UnicodeDecodeError, json.JSONDecodeError, ExecutionError):
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "video_id": video_id,
                "message": "legacy result file failed validation",
            }
        )
        return None
    return _VideoSnapshot(
        video_id=video_id,
        stage_id=stage_row["stage_id"],
        generation=int(stage_row["result_generation"] or 0),
        status=stage_row["status"],
        entries=list(doc.get("succeeded") or []),
        integrity="legacy_unverified",
        bytes_read=len(blob),
    )


def _stat_media(file_path: str, known_size: Any) -> tuple[bool, list[dict[str, Any]]]:
    """Best-effort media availability check; never re-hashes content."""
    issues: list[dict[str, Any]] = []
    if not file_path:
        return False, [{"code": ERROR_RESULT_UNAVAILABLE, "message": "result entry has no file path"}]
    try:
        stat = _stat_file(file_path)
    except FileNotFoundError:
        return False, []
    except PermissionError as exc:
        return False, [
            {
                "code": ERROR_RESULT_UNAVAILABLE,
                "message": f"media stat refused: {exc}",
            }
        ]
    except OSError as exc:
        return False, [
            {
                "code": ERROR_RESULT_UNAVAILABLE,
                "message": f"media stat failed: {exc}",
            }
        ]
    if (
        isinstance(known_size, int)
        and not isinstance(known_size, bool)
        and stat.st_size != known_size
    ):
        issues.append(
            {
                "code": ERROR_RESULT_INTEGRITY_ERROR,
                "message": f"media size {stat.st_size} differs from the recorded "
                f"{known_size}",
            }
        )
    return True, issues


def _stat_file(path: str) -> os.stat_result:
    """Indirection for media stat (tests may observe refusals here)."""
    return os.stat(path)


def _clamp_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        return 20
    return max(1, min(limit, 100))


def _result_snapshot_id(snapshots: dict[str, _VideoSnapshot]) -> str:
    payload = {
        "format": 1,
        "videos": [
            {
                "video_id": video_id,
                "stage_id": snapshots[video_id].stage_id,
                "generation": snapshots[video_id].generation,
                "status": snapshots[video_id].status,
                "result_sha256": _snapshot_digest(snapshots[video_id]),
            }
            for video_id in sorted(snapshots)
        ],
    }
    return canonical_hash(payload)


def _snapshot_digest(snapshot: _VideoSnapshot) -> str:
    payload = {
        "stage_id": snapshot.stage_id,
        "generation": snapshot.generation,
        "clips": [
            [entry.get("clip_id"), entry.get("sha256"), entry.get("size_bytes")]
            for entry in snapshot.entries
        ],
    }
    return canonical_hash(payload)


# ---------------------------------------------------------------------------
# Job status view (design §6.2)
# ---------------------------------------------------------------------------


def build_status_view(
    conn: sqlite3.Connection, job_id: str, *, detail_limit: int = 20,
    detail_offset: int = 0,
) -> JobStatusView:
    job = conn.execute(
        "SELECT status, created_at, updated_at, initialization_state, "
        "last_error_json FROM task_jobs WHERE job_id=?",
        (job_id,),
    ).fetchone()
    if job is None:
        raise ExecutionError(ERROR_INTERNAL_ERROR, "authorized job row is missing")

    video_count = conn.execute(
        "SELECT COUNT(*) FROM task_videos WHERE job_id=?", (job_id,)
    ).fetchone()[0]

    stages = conn.execute(
        "SELECT s.stage_id, s.video_id, s.stage_name, s.clip_id, s.status, "
        "s.attempt_count, s.last_error_json, s.created_at "
        "FROM task_stages s JOIN task_videos v ON s.video_id = v.video_id "
        "WHERE v.job_id=? ORDER BY s.created_at ASC, s.stage_id ASC",
        (job_id,),
    ).fetchall()

    status_counts: Counter[str] = Counter()
    current_stage: str | None = None
    issues: list[str] = []
    for row in stages:
        status_counts[row["status"]] += 1
        if current_stage is None and row["status"] in ("leased", "running"):
            current_stage = row["stage_name"]
        if row["status"] in ("needs_attention", "failed"):
            issues.append(
                f"stage {row['stage_name']} ({row['stage_id'][:8]}) is "
                f"{row['status']}"
            )

    initialization_error: ExecutionError | None = None
    raw_error = job["last_error_json"]
    if raw_error:
        try:
            payload = json.loads(raw_error)
            initialization_error = ExecutionError(
                str(payload.get("code") or ERROR_INTERNAL_ERROR),
                str(payload.get("message") or ""),
                retryable=bool(payload.get("retryable")),
                details=payload.get("details") or {},
            )
        except json.JSONDecodeError:
            initialization_error = ExecutionError(
                ERROR_INTERNAL_ERROR, "stored job error is unreadable"
            )
    if initialization_error is not None:
        issues.append(
            f"initialization error: {initialization_error.code}"
        )

    detail_offset = max(0, int(detail_offset))
    detail_limit = _clamp_limit(detail_limit)
    page_rows = stages[detail_offset : detail_offset + detail_limit]
    details = tuple(
        StageStatusSummary(
            stage_id=row["stage_id"],
            video_id=row["video_id"],
            stage_name=row["stage_name"],
            clip_id=row["clip_id"],
            status=row["status"],
            attempt_count=row["attempt_count"],
            error_message=_stage_error_text(row["last_error_json"]),
        )
        for row in page_rows
    )

    succeeded_count = status_counts.get("succeeded", 0)
    return JobStatusView(
        job_id=job_id,
        job_status=job["status"],
        created_at=job["created_at"],
        updated_at=job["updated_at"],
        video_count=video_count,
        known_stage_count=len(stages),
        stage_status_counts=dict(status_counts),
        current_stage=current_stage,
        issues=tuple(issues),
        initialization_error=initialization_error,
        progress=JobProgress(
            job_initialized=job["initialization_state"] == "complete",
            known_stage_count=len(stages),
            succeeded_stage_count=succeeded_count,
        ),
        details=details,
        detail_total=len(stages),
        detail_limit=detail_limit,
        detail_offset=detail_offset,
    )


def _stage_error_text(raw_error: str | None) -> str | None:
    if not raw_error:
        return None
    try:
        payload = json.loads(raw_error)
    except json.JSONDecodeError:
        return None
    from app.task_engine.execution_models import sanitize_error_message

    message = str(payload.get("message") or "")
    return sanitize_error_message(message) if message else None


def _unused(*args: object) -> None:  # pragma: no cover - placeholder guard
    """Keeps linters quiet about intentionally unused imports."""
