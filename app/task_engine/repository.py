from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence, cast

from app.task_engine.models import (
    ArtifactRef,
    CreateJob,
    JobRecord,
    RetryPolicy,
    StageError,
    StageName,
    StageRecord,
    TaskEvent,
    VideoRecord,
)
from app.task_engine.execution_models import (
    ERROR_DATABASE_BUSY,
    ERROR_IDEMPOTENCY_CONFLICT,
    ERROR_STORAGE_INTEGRITY_ERROR,
    ExecutionError,
    PreparedJob,
    PreparedSubmission,
    PreparedVideo,
    StaleResultError,
    SubmissionResult,
)
from app.task_engine.execution_scopes import scopes_overlap
from app.task_engine.fingerprints import config_hash_from_json as _config_hash_from_json
from app.task_engine.result_snapshots import ResultSnapshotPayload

_ACTIVE_JOB_STATUSES = ("pending", "leased", "running", "retry_wait", "needs_attention")


class TaskEngineError(Exception):
    pass


class ActiveJobConflictError(TaskEngineError):
    def __init__(self, message: str, existing_job_id: str = "", existing_job_status: str = ""):
        super().__init__(message)
        self.existing_job_id = existing_job_id
        self.existing_job_status = existing_job_status


class LeaseOwnershipError(TaskEngineError):
    pass


class StageNotFoundError(TaskEngineError):
    pass


class StaleInitializationError(TaskEngineError):
    """A late initialization success tried to commit against a job that
    already moved on (cancelled, terminal, or initialized by another
    worker).  Callers must treat this as a no-op signal, never as a
    media failure."""

    def __init__(self, job_id: str, status: str, state: str):
        super().__init__(
            f"job {job_id!r} is no longer pending/uninitialized "
            f"(status={status!r}, initialization_state={state!r})"
        )
        self.job_id = job_id
        self.status = status
        self.initialization_state = state


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _directory_key(directory: str) -> str:
    return os.path.normcase(os.path.abspath(directory))


def _scope_key(directory: str, video_paths: list[str] | None) -> str:
    """Compute a stable scope key from directory + sorted video paths.

    Two jobs share the same scope if they target the same directory
    AND the same video_paths (or both have None / empty video_paths).
    """
    dk = _directory_key(directory)
    if not video_paths:
        return f"{dk}:*"
    normalized = sorted(os.path.normcase(os.path.abspath(p)) for p in video_paths)
    import hashlib
    path_hash = hashlib.sha256("|".join(normalized).encode("utf-8")).hexdigest()[:16]
    return f"{dk}:{path_hash}"


def _stage_record(row: sqlite3.Row) -> StageRecord:
    return StageRecord(
        stage_id=row["stage_id"],
        video_id=row["video_id"],
        stage_name=row["stage_name"],
        clip_id=row["clip_id"],
        status=row["status"],
        attempt_count=row["attempt_count"],
        result_generation=row["result_generation"] or 0,
    )


class TaskRepository:
    def __init__(
        self, conn: sqlite3.Connection, retry_policy: RetryPolicy | None = None
    ):
        self._conn = conn
        self._retry_policy = retry_policy or RetryPolicy()
        # Keep only identities, never the full ranking/quality documents.
        self._verified_fanouts: dict[str, tuple[str, str, frozenset[str]]] = {}

    @property
    def conn(self) -> sqlite3.Connection:
        # Exposed so migrations can drive a single outer write transaction;
        # regular callers must prefer the repository methods.
        return self._conn

    def create_job(self, command: CreateJob) -> JobRecord:
        """Compatibility wrapper: freeze endpoints, then submit atomically.

        Endpoint resolution happens here, strictly before the write
        transaction (same as the legacy implementation).
        """
        from app.task_engine.execution_config import prepare_job

        prepared = prepare_job(command)
        result = self.submit_prepared_job(prepared, submission=None)
        return JobRecord(
            job_id=result.job_id,
            directory=command.directory,
            status=result.job_status,
        )

    def assert_no_active_overlap(
        self,
        directory: str,
        video_paths: tuple[str, ...],
        *,
        exclude_job_id: str | None = None,
    ) -> None:
        """Reject any active job whose scope overlaps this submission.

        Shared by every entry point (tools, HTTP API, Quality Lab and
        direct ``create_job`` callers).  Must be invoked by a caller that
        already holds the SQLite write transaction; this method never
        commits or rolls back.
        """
        conn = self._conn
        rows = conn.execute(
            """SELECT job_id, status, directory, config_json FROM task_jobs
               WHERE status IN ('pending','leased','running',
                                'retry_wait','needs_attention')"""
        ).fetchall()
        new_paths = tuple(video_paths or ())
        for row in rows:
            if exclude_job_id is not None and row["job_id"] == exclude_job_id:
                continue
            existing_cfg = (
                json.loads(row["config_json"]) if row["config_json"] else {}
            )
            existing_paths = tuple(existing_cfg.get("video_paths") or ())
            if scopes_overlap(
                directory, new_paths, row["directory"], existing_paths
            ):
                raise ActiveJobConflictError(
                    f"A {row['status']} job ({row['job_id']}) with an overlapping "
                    f"scope already exists (directory {row['directory']!r})",
                    existing_job_id=row["job_id"],
                    existing_job_status=row["status"],
                )

    def commit_strict_initialization(
        self,
        job_id: str,
        expected_request_digest: str,
        videos: tuple[PreparedVideo, ...],
    ) -> None:
        """Atomically finish strict initialization in one short transaction.

        Re-verifies the job is still ``pending``/``uninitialized`` and
        that the frozen submission digest is unchanged, then batch-inserts
        every video row and its ``discover`` stage, flips
        ``initialization_state`` to ``complete`` and the job to
        ``running``, and clears the initialization error.  Any failure
        rolls back — no partial video/stage rows survive.

        Raises ``StaleInitializationError`` when the job moved on while
        the caller was doing out-of-transaction file verification.
        """
        if not videos:
            raise ExecutionError(
                ERROR_STORAGE_INTEGRITY_ERROR,
                "strict initialization requires at least one prepared video",
            )
        conn = self._conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status, initialization_state FROM task_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Job not found: {job_id}")
            if (
                row["status"] != "pending"
                or row["initialization_state"] != "uninitialized"
            ):
                raise StaleInitializationError(
                    job_id, row["status"], row["initialization_state"]
                )
            request_row = conn.execute(
                "SELECT request_digest FROM task_submission_requests WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if request_row is None or request_row["request_digest"] != expected_request_digest:
                raise ExecutionError(
                    ERROR_STORAGE_INTEGRITY_ERROR,
                    "submission digest changed before strict initialization",
                )

            now = _iso(_utcnow())
            for video in videos:
                video_id = uuid.uuid4().hex
                conn.execute(
                    """INSERT INTO task_videos
                       (video_id, job_id, path, fingerprint, status, created_at, updated_at)
                       VALUES (?,?,?,?, 'pending', ?, ?)""",
                    (video_id, job_id, video.path, video.fingerprint, now, now),
                )
                conn.execute(
                    """INSERT INTO task_stages
                       (stage_id, video_id, stage_name, clip_id, input_key, status,
                        attempt_count, created_at, updated_at)
                       VALUES (?,?, 'discover', NULL, ?, 'pending', 0, ?, ?)""",
                    (
                        uuid.uuid4().hex,
                        video_id,
                        f"input:{os.path.basename(video.path)}",
                        now,
                        now,
                    ),
                )
            conn.execute(
                "UPDATE task_jobs SET status='running', "
                "initialization_state='complete', last_error_json=NULL, "
                "updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            self._append_event(
                "job.initialized",
                {
                    "job_id": job_id,
                    "video_count": len(videos),
                    "initialization": "strict",
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def record_initialization_error(self, job_id: str, error: ExecutionError) -> None:
        """Persist a strict initialization failure conditionally.

        Applies only while the job is still ``pending`` +
        ``uninitialized``: late observations after a cancellation (or any
        other state change) are silently ignored.  Owns one short
        transaction.
        """
        conn = self._conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status, initialization_state FROM task_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Job not found: {job_id}")
            if (
                row["status"] != "pending"
                or row["initialization_state"] != "uninitialized"
            ):
                conn.rollback()
                return
            now = _iso(_utcnow())
            error_payload = {
                "code": error.code,
                "message": error.message,
                "retryable": error.retryable,
                "details": error.details,
            }
            conn.execute(
                "UPDATE task_jobs SET status='needs_attention', "
                "initialization_state='uninitialized', last_error_json=?, "
                "updated_at=? WHERE job_id=?",
                (json.dumps(error_payload), now, job_id),
            )
            self._append_event(
                "job.initialization_failed",
                {
                    "job_id": job_id,
                    "code": error.code,
                    "missing_paths": list(error.details.get("missing_paths") or []),
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def submit_prepared_job(
        self,
        prepared: PreparedJob,
        submission: PreparedSubmission | None = None,
    ) -> SubmissionResult:
        """Atomically submit a prepared job with optional dedup record.

        Inside one ``BEGIN IMMEDIATE`` transaction: same-key re-check →
        shared overlap check → INSERT job → INSERT submission request →
        single commit.  Any failure rolls everything back.  No endpoint
        resolver is ever called inside the transaction.
        """
        command = prepared.command
        config = json.loads(command.config_json) if command.config_json else {}
        directory = command.directory
        video_paths = tuple(config.get("video_paths") or ())
        conn = self._conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        job_id = uuid.uuid4().hex
        operation_id: str | None = None
        try:
            if submission is not None:
                existing = conn.execute(
                    "SELECT job_id, operation_id, request_digest, "
                    "normalized_request_json FROM task_submission_requests "
                    "WHERE namespace=? AND request_key=?",
                    (submission.namespace, submission.request_key),
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != submission.request_digest:
                        raise ExecutionError(
                            ERROR_IDEMPOTENCY_CONFLICT,
                            "same request_key was already submitted with "
                            "different parameters",
                        )
                    job_row = conn.execute(
                        "SELECT status, config_json FROM task_jobs WHERE job_id=?",
                        (existing["job_id"],),
                    ).fetchone()
                    if job_row is None:
                        raise ExecutionError(
                            ERROR_STORAGE_INTEGRITY_ERROR,
                            "submission request references a missing job",
                        )
                    result = SubmissionResult(
                        job_id=existing["job_id"],
                        operation_id=existing["operation_id"],
                        job_status=job_row["status"],
                        reused=True,
                        selected_video_count=_selected_count_from_normalized(
                            existing["normalized_request_json"]
                        ),
                        config_hash=_config_hash_from_json(job_row["config_json"]),
                    )
                    conn.commit()
                    return result

            # Shared cross-entry overlap guard (raises ActiveJobConflictError).
            self.assert_no_active_overlap(directory, video_paths)

            now = _iso(_utcnow())
            initialization_state = (
                "uninitialized" if submission is not None else "legacy"
            )
            conn.execute(
                """INSERT INTO task_jobs
                   (job_id, directory, directory_key, config_json, job_limit,
                    extensions, status, initialization_state, created_at, updated_at)
                   VALUES (?,?,?,?,?,?, 'pending', ?, ?, ?)""",
                (
                    job_id,
                    command.directory,
                    _directory_key(command.directory),
                    command.config_json,
                    command.limit,
                    command.extensions,
                    initialization_state,
                    now,
                    now,
                ),
            )
            if submission is not None:
                operation_id = "op_" + uuid.uuid4().hex
                conn.execute(
                    """INSERT INTO task_submission_requests
                       (namespace, request_key, operation_id, request_digest,
                        scope_id, scope_revision, normalized_request_json,
                        input_contract_version, job_id, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        submission.namespace,
                        submission.request_key,
                        operation_id,
                        submission.request_digest,
                        submission.scope_id,
                        submission.scope_revision,
                        submission.normalized_request_json,
                        1,
                        job_id,
                        now,
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return SubmissionResult(
            job_id=job_id,
            operation_id=operation_id,
            job_status="pending",
            reused=False,
            selected_video_count=len(video_paths),
            config_hash=prepared.config_hash,
        )

    def append_command(self, job_id: str, kind: str, payload: dict[str, Any]) -> str:
        command_id = uuid.uuid4().hex
        try:
            self._conn.execute(
                """INSERT INTO task_commands
                   (command_id, job_id, kind, payload_json, status, created_at)
                   VALUES (?,?,?,?, 'pending', ?)""",
                (command_id, job_id, kind, json.dumps(payload), _iso(_utcnow())),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            self._conn.rollback()
            raise
        return command_id

    def add_video(self, job_id: str, path: str, fingerprint: str) -> VideoRecord:
        existing = self._find_video(job_id, path)
        if existing is not None:
            return existing
        video_id = uuid.uuid4().hex
        now = _iso(_utcnow())
        try:
            self._conn.execute(
                """INSERT INTO task_videos
                   (video_id, job_id, path, fingerprint, status, created_at, updated_at)
                   VALUES (?,?,?,?, 'pending', ?, ?)""",
                (video_id, job_id, path, fingerprint, now, now),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            self._conn.rollback()
            existing = self._find_video(job_id, path)
            if existing is not None:
                return existing
            raise
        return VideoRecord(
            video_id=video_id,
            job_id=job_id,
            path=path,
            fingerprint=fingerprint,
            status="pending",
        )

    def ensure_stage(
        self,
        video_id: str,
        name: StageName,
        input_key: str,
        clip_id: str | None = None,
    ) -> StageRecord:
        existing = self._find_stage(video_id, name, input_key, clip_id)
        if existing is not None:
            return existing
        stage_id = uuid.uuid4().hex
        now = _iso(_utcnow())
        try:
            self._conn.execute(
                """INSERT INTO task_stages
                   (stage_id, video_id, stage_name, clip_id, input_key, status,
                    attempt_count, created_at, updated_at)
                   VALUES (?,?,?,?,?, 'pending', 0, ?, ?)""",
                (stage_id, video_id, name, clip_id, input_key, now, now),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            self._conn.rollback()
            existing = self._find_stage(video_id, name, input_key, clip_id)
            if existing is not None:
                return existing
            raise
        return StageRecord(
            stage_id=stage_id,
            video_id=video_id,
            stage_name=name,
            clip_id=clip_id,
            status="pending",
            attempt_count=0,
        )

    def ensure_clip_fanout(self, video_id: str, job_id: str) -> bool:
        """Reconcile the ranked clip IDs as a unit. False means the job moved on."""
        from app.task_engine.artifacts.resolve import rank_manifest_row, read_rank_for_fanout

        conn = self._conn
        rank = rank_manifest_row(conn, video_id)
        identity = (rank["artifact_id"], rank["sha256"])

        def existing_ids() -> list[str]:
            return [row[0] for row in conn.execute(
                "SELECT clip_id FROM task_stages WHERE video_id=? AND stage_name='gif_clip'",
                (video_id,),
            )]

        cached = self._verified_fanouts.get(video_id)
        if cached is not None and cached[:2] == identity:
            current = existing_ids()
            if len(current) == len(cached[2]) and frozenset(current) == cached[2] and (
                current or conn.execute(
                    "SELECT 1 FROM task_stages WHERE video_id=? AND stage_name='materialize'",
                    (video_id,),
                ).fetchone()
            ):
                return True

        # File and lineage validation is expensive. Do it outside the write
        # lock, then recheck the registered identity before adding any rows.
        manifest = read_rank_for_fanout(conn, video_id, rank)
        clip_ids = [clip["clip_id"] for clip in manifest["clips"]]
        expected = frozenset(clip_ids)
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                """SELECT 1 FROM task_videos v JOIN task_jobs j USING(job_id)
                   WHERE v.video_id=? AND j.job_id=?
                     AND j.status IN ('pending','running','leased')
                     AND v.status IN ('pending','running','leased')
                     AND NOT EXISTS (SELECT 1 FROM task_commands c
                                     WHERE c.job_id=j.job_id AND c.kind='cancel'
                                       AND c.status='pending')""",
                (video_id, job_id),
            ).fetchone()
            if not active:
                conn.rollback()
                return False
            latest = rank_manifest_row(conn, video_id)
            if (latest["artifact_id"], latest["sha256"]) != identity:
                conn.rollback()
                return False
            current = existing_ids()
            existing = set(current)
            if len(existing) != len(current) or not existing <= expected:
                raise ValueError(f"Unknown or duplicate gif_clip stages for video {video_id!r}")
            pending: list[tuple[str, str | None, str]] = [
                ("gif_clip", cid, f"from:rank_dedup:clip:{cid}")
                for cid in clip_ids if cid not in existing
            ]
            if not expected and not conn.execute(
                "SELECT 1 FROM task_stages WHERE video_id=? AND stage_name='materialize'",
                (video_id,),
            ).fetchone():
                pending.append(("materialize", None, f"from:rank_dedup:{identity[0]}"))
            if pending:
                # Preserve the old manifest-order enqueueing even though
                # every row now commits together. Claim order breaks
                # timestamp ties by the random stage ID.
                start = _utcnow()
                inserts = []
                for i, (name, cid, key) in enumerate(pending):
                    ts = _iso(start + timedelta(microseconds=i))
                    inserts.append((uuid.uuid4().hex, video_id, name, cid, key, ts, ts))
                conn.executemany(
                    """INSERT INTO task_stages (stage_id,video_id,stage_name,clip_id,
                           input_key,status,attempt_count,created_at,updated_at)
                       VALUES (?,?,?,?,?,'pending',0,?,?)""",
                    inserts,
                )
                event = {
                    "video_id": video_id, "job_id": job_id, "clip_count": len(expected),
                    "action": "create_gif_clip_stages" if expected else "zero_clips_materialize_direct",
                }
                if "favorite_ranking" in manifest:
                    event["favorite_ranking"] = manifest["favorite_ranking"]
                self._append_event("rank_dedup.completed", event)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if len(self._verified_fanouts) >= 256:
            self._verified_fanouts.pop(next(iter(self._verified_fanouts)))
        self._verified_fanouts[video_id] = (*identity, expected)
        return True

    def claim_stage(
        self,
        worker_id: str,
        now: datetime,
        lease_seconds: int = 90,
        stage_names: Sequence[str] | None = None,
    ) -> StageRecord | None:
        now_iso = _iso(now)
        lease_expires = _iso(now + timedelta(seconds=lease_seconds))
        conn = self._conn
        # Ensure no stale implicit transaction is open before BEGIN IMMEDIATE.
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            filters = [
                """(status = 'pending'
                      OR (status = 'retry_wait' AND retry_at <= ?)
                      OR (status IN ('leased','running') AND lease_expires_at <= ?))""",
                # Older workers could create successors just after cancellation.
                # Never publish them, even after the command itself is consumed.
                """NOT EXISTS (
                       SELECT 1 FROM task_videos v JOIN task_jobs j USING(job_id)
                       WHERE v.video_id=task_stages.video_id
                         AND (j.status='cancelled' OR v.status='cancelled')
                   )""",
                # Materialize claim readiness is decided in SQL so a
                # blocked materialize never hides later claimable stages:
                # either every gif_clip stage of the video is terminal, or
                # the stage carries verified rank_dedup zero-clip evidence
                # (input_key references an existing manifest artifact).
                # ``no gif_clip rows`` alone never proves a zero result.
                """(stage_name != 'materialize' OR (
                      (EXISTS (SELECT 1 FROM task_stages g
                               WHERE g.video_id = task_stages.video_id
                                 AND g.stage_name = 'gif_clip')
                       AND NOT EXISTS (SELECT 1 FROM task_stages g
                                       WHERE g.video_id = task_stages.video_id
                                         AND g.stage_name = 'gif_clip'
                                         AND g.status IN
                                             ('pending','leased','running',
                                              'retry_wait')))
                      OR (
                        NOT EXISTS (SELECT 1 FROM task_stages g
                                    WHERE g.video_id = task_stages.video_id
                                      AND g.stage_name = 'gif_clip')
                        AND input_key LIKE 'from:rank_dedup:%'
                        AND EXISTS (SELECT 1 FROM task_artifacts a
                                    WHERE a.artifact_id =
                                          substr(input_key, 17))
                      )
                    ))""",
            ]
            params: list[object] = [now_iso, now_iso]
            if stage_names is not None:
                names = tuple(str(name) for name in stage_names)
                if not names:
                    conn.rollback()
                    return None
                placeholders = ",".join("?" for _ in names)
                filters.append(f"stage_name IN ({placeholders})")
                params.extend(names)
            where = " AND ".join(filters)
            row = conn.execute(
                f"""SELECT * FROM task_stages
                   WHERE {where}
                   ORDER BY created_at ASC, stage_id ASC
                   LIMIT 1""",
                params,
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            attempt_count = row["attempt_count"] + 1
            conn.execute(
                """UPDATE task_stages
                   SET status='leased', lease_owner=?, lease_expires_at=?,
                       retry_at=NULL, attempt_count=?, updated_at=?
                   WHERE stage_id=?""",
                (worker_id, lease_expires, attempt_count, now_iso, row["stage_id"]),
            )
            self._append_event(
                "stage.claimed",
                {
                    "stage_id": row["stage_id"],
                    "video_id": row["video_id"],
                    "stage_name": row["stage_name"],
                    "worker_id": worker_id,
                    "attempt_count": attempt_count,
                    "lease_expires_at": lease_expires,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return StageRecord(
            stage_id=row["stage_id"],
            video_id=row["video_id"],
            stage_name=row["stage_name"],
            clip_id=row["clip_id"],
            status="leased",
            attempt_count=attempt_count,
            result_generation=row["result_generation"] or 0,
        )

    def complete_stage(self, stage_id: str, worker_id: str, output_key: str) -> None:
        now_iso = _iso(_utcnow())
        conn = self._conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._lease_check(stage_id, worker_id)
            conn.execute(
                """UPDATE task_stages
                   SET status='succeeded', output_key=?, lease_owner=NULL,
                       lease_expires_at=NULL, last_error_json=NULL, updated_at=?
                   WHERE stage_id=?""",
                (output_key, now_iso, stage_id),
            )
            self._append_event(
                "stage.completed",
                {
                    "stage_id": stage_id,
                    "video_id": row["video_id"],
                    "stage_name": row["stage_name"],
                    "worker_id": worker_id,
                    "output_key": output_key,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def complete_stage_with_artifacts(
        self,
        stage_id: str,
        worker_id: str,
        output_key: str,
        artifacts: tuple[ArtifactRef, ...],
        needs_attention: bool = False,
        attention_message: str | None = None,
        *,
        expected_generation: int = 0,
        result_snapshot: ResultSnapshotPayload | None = None,
    ) -> None:
        """Atomically complete a stage and persist its artifacts.

        All artifact file validation (SHA-256, size) and, for materialize,
        the result snapshot preparation must be done by the caller BEFORE
        calling this method to avoid holding the SQLite write lock during
        I/O.

        Inside a single ``BEGIN IMMEDIATE`` transaction:

        1. Fetch the stage row and verify ``expected_generation`` FIRST
           for materialize/generation-bound commits: a real retry
           invalidation clears the lease AND bumps the generation, so a
           stale execution must end with ``StaleResultError`` (never a
           misleading ``LeaseOwnershipError`` that a recovery path could
           mistake for "no cache").
        2. Verify status and lease ownership.
        3. Validate artifact ownership (job/video/stage/clip consistency).
        4. Upsert every artifact with dedup collision detection.
        5. Persist the immutable result snapshot row (materialize only).
        6. Update stage to its terminal status, clear lease.
        7. Write the completion event.
        8. One commit — any failure rolls everything back.
        """
        from app.task_engine.artifacts import (
            ArtifactCollisionError,
            insert_artifact_dedup,
        )

        conn = self._conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 1. Fetch the row and check the result generation BEFORE the
            #    lease: retry invalidation clears the lease too, so the
            #    generation mismatch is the meaningful signal for a stale
            #    execution.
            stage_row = self._conn.execute(
                "SELECT * FROM task_stages WHERE stage_id=?", (stage_id,)
            ).fetchone()
            if stage_row is None:
                raise StageNotFoundError(f"unknown stage {stage_id!r}")
            stage_name = stage_row["stage_name"]
            current_generation = stage_row["result_generation"] or 0
            if (
                stage_name == "materialize"
                or result_snapshot is not None
                or expected_generation != 0
            ):
                if current_generation != expected_generation:
                    raise StaleResultError(
                        stage_id, expected_generation, current_generation
                    )

            # 2. Lease ownership: the stage must still be leased by us.
            if stage_row["status"] not in ("leased", "running") or (
                stage_row["lease_owner"] != worker_id
            ):
                raise LeaseOwnershipError(
                    f"worker {worker_id!r} does not hold the lease for stage "
                    f"{stage_id!r}"
                )
            if stage_name == "materialize" and result_snapshot is None:
                raise ValueError(
                    f"materialize stage {stage_id} requires a validated "
                    f"result snapshot"
                )

            # 3. Validate artifact ownership consistency.
            video_id = stage_row["video_id"]
            job_row = conn.execute(
                "SELECT job_id FROM task_videos WHERE video_id=?",
                (video_id,),
            ).fetchone()
            if job_row is None:
                raise ValueError(f"Video {video_id} not found for stage {stage_id}")
            job_id = job_row["job_id"]
            stage_clip_id = stage_row["clip_id"] or None

            # Cancellation may have arrived during a long recovery hash.
            # Serialize this check with the snapshot write. The command
            # consumer will cancel the stage and release the lease.
            if stage_name == "materialize" and conn.execute(
                "SELECT 1 FROM task_commands WHERE job_id=? AND kind='cancel' "
                "AND status='pending' LIMIT 1", (job_id,),
            ).fetchone():
                raise LeaseOwnershipError("Pending cancellation preempts publication commit")

            for ref in artifacts:
                if ref.stage_id != stage_id:
                    raise ValueError(
                        f"Artifact {ref.artifact_id} stage_id {ref.stage_id!r} "
                        f"!= stage {stage_id!r}"
                    )
                if ref.job_id != job_id:
                    raise ValueError(
                        f"Artifact {ref.artifact_id} belongs to job {ref.job_id}, "
                        f"not {job_id}"
                    )
                if ref.video_id != video_id:
                    raise ValueError(
                        f"Artifact {ref.artifact_id} belongs to video {ref.video_id}, "
                        f"not {video_id}"
                    )
                if ref.stage_name != stage_name:
                    raise ValueError(
                        f"Artifact {ref.artifact_id} stage_name {ref.stage_name} "
                        f"!= {stage_name}"
                    )
                # P0-1: Reject empty stage_id — every artifact must be
                # associated with a real stage.
                if not ref.stage_id:
                    raise ValueError(
                        f"Artifact {ref.artifact_id} has empty stage_id; "
                        f"production adapters must set context.stage_id"
                    )
                # P0-1: Reject 'generic' artifact_kind for new records.
                # Existing records with 'generic' are allowed (backwards compat)
                # but new artifacts must carry a specific kind.
                if ref.artifact_kind == "generic":
                    # Check if this artifact_id already exists with 'generic'.
                    existing_kind = conn.execute(
                        "SELECT artifact_kind FROM task_artifacts WHERE artifact_id=?",
                        (ref.artifact_id,),
                    ).fetchone()
                    if existing_kind is None:
                        raise ValueError(
                            f"Artifact {ref.artifact_id} has artifact_kind='generic'; "
                            f"new artifacts must specify a concrete kind"
                        )
                ref_clip = ref.clip_id or None
                if ref_clip != stage_clip_id:
                    raise ValueError(
                        f"Artifact {ref.artifact_id} clip_id {ref_clip!r} "
                        f"!= {stage_clip_id!r}"
                    )

            # 4. Upsert all artifacts (dedup with collision detection).
            for ref in artifacts:
                insert_artifact_dedup(conn, ref)

            # 5. Persist the immutable snapshot row (materialize only).
            if result_snapshot is not None:
                self._insert_result_snapshot(conn, result_snapshot, job_id, video_id)

            # 6. Update stage.  P0-2: needs_attention completes the stage
            # while flagging it for human review (still persists artifacts).
            now_iso = _iso(_utcnow())
            if needs_attention:
                status = "needs_attention"
                err_json = json.dumps({
                    "code": "publish_failure",
                    "message": attention_message or "stage completed with publish failures",
                    "transient": False,
                })
            else:
                status = "succeeded"
                err_json = None
            conn.execute(
                """UPDATE task_stages
                   SET status=?, output_key=?, lease_owner=NULL,
                       lease_expires_at=NULL, last_error_json=?, updated_at=?
                   WHERE stage_id=?""",
                (status, output_key, err_json, now_iso, stage_id),
            )

            # 7. Write event.
            self._append_event(
                "stage.needs_attention" if needs_attention else "stage.completed",
                {
                    "stage_id": stage_id,
                    "video_id": video_id,
                    "stage_name": stage_name,
                    "worker_id": worker_id,
                    "output_key": output_key,
                    "artifact_count": len(artifacts),
                    "result_generation": current_generation,
                },
            )

            # 8. Single commit.
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _insert_result_snapshot(
        self,
        conn: sqlite3.Connection,
        snapshot: ResultSnapshotPayload,
        job_id: str,
        video_id: str,
    ) -> None:
        """Insert the immutable snapshot row after field cross-checks."""
        if snapshot.job_id != job_id or snapshot.video_id != video_id:
            raise ExecutionError(
                ERROR_STORAGE_INTEGRITY_ERROR,
                "result snapshot identity does not match the stage's job/video",
            )
        if not isinstance(snapshot.result_bytes, (bytes, bytearray)):
            raise ExecutionError(
                ERROR_STORAGE_INTEGRITY_ERROR,
                "result snapshot payload must carry raw bytes",
            )
        if len(snapshot.result_bytes) != snapshot.result_size:
            raise ExecutionError(
                ERROR_STORAGE_INTEGRITY_ERROR,
                "result snapshot size mismatch",
            )
        if len(snapshot.manifest_bytes) != snapshot.manifest_size:
            raise ExecutionError(
                ERROR_STORAGE_INTEGRITY_ERROR,
                "manifest snapshot size mismatch",
            )
        conn.execute(
            """INSERT INTO task_result_snapshots
               (stage_id, generation, job_id, video_id,
                result_bytes, result_sha256, result_size,
                manifest_bytes, manifest_sha256, manifest_size,
                format_version, outcome, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                snapshot.stage_id,
                snapshot.generation,
                snapshot.job_id,
                snapshot.video_id,
                bytes(snapshot.result_bytes),
                snapshot.result_sha256,
                snapshot.result_size,
                bytes(snapshot.manifest_bytes),
                snapshot.manifest_sha256,
                snapshot.manifest_size,
                snapshot.format_version,
                snapshot.outcome,
                _iso(_utcnow()),
            ),
        )

    def fail_stage(self, stage_id: str, worker_id: str, error: StageError) -> None:
        now = _utcnow()
        now_iso = _iso(now)
        conn = self._conn
        policy = self._retry_policy
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._lease_check(stage_id, worker_id)
            attempts = row["attempt_count"]
            if error.transient and attempts < policy.max_attempts:
                backoff = min(
                    policy.base_delay_seconds * 2 ** (attempts - 1),
                    policy.max_delay_seconds,
                )
                status = "retry_wait"
                retry_at = _iso(now + timedelta(seconds=backoff))
            else:
                status = "needs_attention"
                retry_at = None
            conn.execute(
                """UPDATE task_stages
                   SET status=?, retry_at=?, lease_owner=NULL, lease_expires_at=NULL,
                       last_error_json=?, updated_at=?
                   WHERE stage_id=?""",
                (
                    status,
                    retry_at,
                    json.dumps(
                        {
                            "code": error.code,
                            "message": error.message,
                            "transient": error.transient,
                        }
                    ),
                    now_iso,
                    stage_id,
                ),
            )
            self._append_event(
                "stage.failed",
                {
                    "stage_id": stage_id,
                    "video_id": row["video_id"],
                    "stage_name": row["stage_name"],
                    "worker_id": worker_id,
                    "error_code": error.code,
                    "transient": error.transient,
                    "status": status,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def list_events(self, *, after_id: int = 0, limit: int = 200, latest: bool = False) -> list[TaskEvent]:
        limit = max(1, min(limit, 1000))
        order = "DESC" if latest else "ASC"
        rows = self._conn.execute(
            f"""SELECT event_id, kind, payload_json, created_at FROM task_events
                WHERE event_id > ? ORDER BY event_id {order} LIMIT ?""",
            (after_id, limit),
        ).fetchall()
        if latest:
            rows.reverse()
        return [
            TaskEvent(
                event_id=row["event_id"],
                kind=row["kind"],
                payload=json.loads(row["payload_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def _find_active_job_id(self, directory_key: str) -> str | None:
        placeholders = ",".join("?" for _ in _ACTIVE_JOB_STATUSES)
        row = self._conn.execute(
            f"""SELECT job_id FROM task_jobs
                WHERE directory_key=? AND status IN ({placeholders})
                ORDER BY created_at ASC, job_id ASC
                LIMIT 1""",
            (directory_key, *_ACTIVE_JOB_STATUSES),
        ).fetchone()
        return row["job_id"] if row is not None else None

    def _find_active_jobs(self, directory_key: str) -> list[sqlite3.Row]:
        """Return ALL active jobs (any status in _ACTIVE_JOB_STATUSES) for the directory_key."""
        placeholders = ",".join("?" for _ in _ACTIVE_JOB_STATUSES)
        return list(self._conn.execute(
            f"""SELECT job_id, config_json FROM task_jobs
                WHERE directory_key=? AND status IN ({placeholders})
                ORDER BY created_at ASC, job_id ASC""",
            (directory_key, *_ACTIVE_JOB_STATUSES),
        ).fetchall())

    def _find_video(self, job_id: str, path: str) -> VideoRecord | None:
        row = self._conn.execute(
            "SELECT * FROM task_videos WHERE job_id=? AND path=?",
            (job_id, path),
        ).fetchone()
        if row is None:
            return None
        return VideoRecord(
            video_id=row["video_id"],
            job_id=row["job_id"],
            path=row["path"],
            fingerprint=row["fingerprint"],
            status=row["status"],
        )

    def _find_stage(
        self, video_id: str, name: StageName, input_key: str, clip_id: str | None
    ) -> StageRecord | None:
        row = self._conn.execute(
            """SELECT * FROM task_stages
               WHERE video_id=? AND stage_name=?
                 AND COALESCE(clip_id, '')=COALESCE(?, '') AND input_key=?""",
            (video_id, name, clip_id, input_key),
        ).fetchone()
        return _stage_record(row) if row is not None else None

    def _lease_check(self, stage_id: str, worker_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self._conn.execute(
            "SELECT * FROM task_stages WHERE stage_id=?", (stage_id,)
        ).fetchone()
        if row is None:
            raise StageNotFoundError(f"unknown stage {stage_id!r}")
        if row["status"] not in ("leased", "running") or row["lease_owner"] != worker_id:
            raise LeaseOwnershipError(
                f"worker {worker_id!r} does not hold the lease for stage {stage_id!r}"
            )
        return row

    def _append_event(self, kind: str, payload: dict[str, Any]) -> int:
        cursor = self._conn.execute(
            "INSERT INTO task_events (kind, payload_json, created_at) VALUES (?,?,?)",
            (kind, json.dumps(payload), _iso(_utcnow())),
        )
        # An INSERT always produces a rowid; typeshed types it as int | None.
        return cast(int, cursor.lastrowid)


def _selected_count_from_normalized(normalized_request_json: str) -> int:
    try:
        payload = json.loads(normalized_request_json) if normalized_request_json else {}
        paths = payload.get("selected_video_paths") or []
        return len(paths)
    except (json.JSONDecodeError, TypeError):
        return 0
