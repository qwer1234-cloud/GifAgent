from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:
    import threading

from app.task_engine.fingerprints import sha256_file
from app.task_engine.execution_models import StaleResultError
from app.task_engine.models import (
    ArtifactRef,
    RetryPolicy,
    StageError,
    StageName,
    StageRecord,
)
from app.task_engine.repository import (
    LeaseOwnershipError,
    TaskRepository,
)
from app.task_engine.stages import StageAdapter, StageContext, StageResult

GPU_STAGES: tuple[StageName, ...] = ("vlm", "refine", "rank_dedup")
CPU_STAGES: tuple[StageName, ...] = (
    "discover", "sample", "synthesize", "gif_clip", "materialize",
)

_RESULT_FILE = ".stage_result.json"

_MAX_CHILD_OUTPUT_CHARS = 4096


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _decode_child_output(value: bytes | str | None) -> str:
    """Decode captured subprocess output without raising on invalid bytes."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _child_output_excerpt(exc: subprocess.CalledProcessError) -> str:
    """Return a bounded, readable excerpt of a failed child's output.

    Prefers stderr and falls back to stdout only when stderr is empty.
    The returned tail is capped so failure diagnostics stored in task DB
    rows cannot grow without limit.
    """
    text = _decode_child_output(getattr(exc, "stderr", None)).strip()
    if not text:
        text = _decode_child_output(getattr(exc, "stdout", None)).strip()
    if len(text) <= _MAX_CHILD_OUTPUT_CHARS:
        return text
    return f"[child output truncated] {text[-_MAX_CHILD_OUTPUT_CHARS:]}"


def classify_error(exc: Exception, stage_name: StageName) -> StageError:
    """Classify an exception into a transient or attention StageError.

    Transient errors are eligible for automatic retry; attention errors
    require human intervention.
    """
    # ------------------------------------------------------------------
    # SQLite busy / locked — transient
    # ``sqlite3.BusyError`` was added in Python 3.13 and is not always
    # available; fall back to checking the message on OperationalError.
    # ------------------------------------------------------------------
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        if "busy" in msg or "locked" in msg:
            return StageError("db_busy", str(exc), transient=True)

    # ------------------------------------------------------------------
    # HTTP rate-limit / server error — transient
    # Duck-type for ``response`` attribute so we don't force an httpx
    # dependency at import time.
    # ------------------------------------------------------------------
    if hasattr(exc, "response") and hasattr(exc.response, "status_code"):
        sc = exc.response.status_code
        if sc in (429, 502, 503, 504):
            return StageError(f"http_{sc}", str(exc), transient=True)

    # ------------------------------------------------------------------
    # subprocess.CalledProcessError — ffmpeg specific failures are
    # attention; all others are transient.
    # ------------------------------------------------------------------
    if isinstance(exc, subprocess.CalledProcessError):
        cmd_str = (
            " ".join(exc.cmd)
            if isinstance(exc.cmd, (list, tuple))
            else str(exc.cmd)
        )
        message = str(exc)
        excerpt = _child_output_excerpt(exc)
        if excerpt:
            message = f"{message}\n[child output]\n{excerpt}"
        if "ffmpeg" in cmd_str.lower():
            return StageError("ffmpeg_error", message, transient=False)
        return StageError("process_error", message, transient=True)

    # ------------------------------------------------------------------
    # OSError (incl. FileNotFoundError, PermissionError) — classify by
    # message keywords.
    # ------------------------------------------------------------------
    if isinstance(exc, OSError):
        msg = str(exc).lower()
        # Attention: the media file itself is missing or invalid.
        if any(kw in msg for kw in ("no such file", "invalid data", "not a valid")):
            return StageError("invalid_media", str(exc), transient=False)
        # Other I/O errors, including full disks and unavailable shares, can be retried.
        return StageError("io_error", str(exc), transient=True)

    # ------------------------------------------------------------------
    # ModelNotFoundError — attention
    # Check by class name so we don't force an import of the VLM module.
    # ------------------------------------------------------------------
    if "ModelNotFound" in type(exc).__name__:
        return StageError("model_not_found", str(exc), transient=False)

    # ------------------------------------------------------------------
    # Checksum mismatch — attention (indicates corrupted artifacts)
    # ------------------------------------------------------------------
    exc_msg = str(exc).lower()
    if "checksum" in exc_msg or "sha256" in exc_msg:
        return StageError("checksum_mismatch", str(exc), transient=False)

    # ------------------------------------------------------------------
    # ffmpeg mentioned in exception message — attention
    # ------------------------------------------------------------------
    if "ffmpeg" in exc_msg:
        return StageError("ffmpeg_error", str(exc), transient=False)

    # ------------------------------------------------------------------
    # Default — transient (most unexpected errors are transient)
    # ------------------------------------------------------------------
    return StageError("unknown", str(exc), transient=True)


class TaskWorker:
    """Single-writer worker that claims and runs pipeline stages.

    A ``TaskWorker`` is the *only* component that should advance a stage's
    lifecycle (pending → leased → running → succeeded / retry_wait /
    needs_attention).  It runs a single stage per ``run_once`` call and
    can be driven in a loop via ``run_forever``.

    Parameters
    ----------
    repo:
        The ``TaskRepository`` that owns the database connection.
    worker_id:
        Unique identifier for this worker (used for lease ownership).
    adapters:
        Mapping from ``StageName`` to ``StageAdapter`` implementations.
    retry_policy:
        Override the default back-off parameters.
    lease_seconds:
        Duration (seconds) a claimed stage remains leased before it can
        be reclaimed by another worker.  Default 90.
    heartbeat_seconds:
        Interval (seconds) between lease-renewal heartbeats.  Defaults to
        ``max(1, lease_seconds // 3)``.  Must be less than ``lease_seconds``.
    db_path:
        Path to the SQLite task database file, used by the heartbeat thread
        to open its own connection.  If not provided, derived from the
        repository connection's PRAGMA database_list.
    """

    _RESULT_FILE = _RESULT_FILE

    def __init__(
        self,
        repo: TaskRepository,
        worker_id: str,
        adapters: dict[StageName, StageAdapter],
        retry_policy: RetryPolicy | None = None,
        lease_seconds: int = 90,
        heartbeat_seconds: int | None = None,
        db_path: str | None = None,
        stage_names: Sequence[str] | None = None,
    ) -> None:
        self._repo = repo
        self._worker_id = worker_id
        self._adapters = dict(adapters)
        self._retry_policy = retry_policy or RetryPolicy()
        self._lease_seconds = max(1, lease_seconds)
        self._heartbeat_seconds = heartbeat_seconds or max(1, self._lease_seconds // 3)
        self._db_path = db_path
        self._stage_names = tuple(stage_names) if stage_names is not None else None
        self._stage_claims = 0
        # P1-4: Thread-safe lease-lost flag checked before committing stage results.
        self._lease_lost = False
        self._lease_lock = __import__("threading").Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def stage_claims(self) -> int:
        """Number of stage attempts claimed by this worker, including retries."""
        return self._stage_claims

    def run_once(self, now: datetime | None = None) -> bool:
        """Claim one stage, run it, and record the outcome.

        Also checks for pending jobs that need initialisation (directory
        scanning, video + stage creation) before trying to claim stages.
        When no stage is claimable, consumes pending retry/cancel commands
        so jobs stuck in ``needs_attention`` (or another terminal state)
        can still be reset by the normal worker loop.

        Return True for any progress, including initialization, commands
        and interrupted-job recovery. These may schedule work for another
        worker without claiming a stage here.
        """
        now = now or _utcnow()

        # 0. Initialise any pending jobs (discover videos, create stages).
        initialized = self._initialize_pending_jobs()
        if initialized > 0:
            return True

        # 1. Claim a stage.  ``None`` means the queue is empty.
        stage = self._repo.claim_stage(
            self._worker_id,
            now,
            lease_seconds=self._lease_seconds,
            stage_names=self._stage_names,
        )
        if stage is None:
            # 1b. No stage is claimable -- consume pending retry/cancel
            # commands.  The orchestrator owns every state transition, so
            # command semantics stay centralized in ``advance_job``.
            if self._consume_pending_commands() > 0:
                return True
            return self._resume_interrupted_jobs()

        self._stage_claims += 1
        return self._run_stage(stage, now)

    def drain(self) -> int:
        """Drain all available work and return the number of stages claimed in this call."""
        before = self.stage_claims
        while self.run_once():
            pass
        return self.stage_claims - before

    def run_forever(
        self,
        poll_seconds: float = 1.0,
        stop_event: threading.Event | None = None,
    ) -> int:
        """Run ``run_once`` in a loop, sleeping when idle.

        When *stop_event* (a ``threading.Event``) is set the method
        exits after finishing its current iteration.

        Return the number of stage attempts claimed in this call.
        """
        import time

        before = self.stage_claims
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if not self.run_once():
                if stop_event is not None and stop_event.is_set():
                    break
                time.sleep(poll_seconds)
        return self.stage_claims - before

    def heartbeat(self, stage_id: str, now: datetime | None = None) -> None:
        """Extend the lease on a running stage.

        This is safe to call from a background thread or signal handler.
        If the database is locked the update is silently skipped — the lease
        will expire naturally and the stage will be reclaimed by another
        worker.
        """
        now = now or _utcnow()
        expires = now + timedelta(seconds=self._lease_seconds)
        try:
            self._repo.conn.execute("BEGIN IMMEDIATE")
            self._repo.conn.execute(
                "UPDATE task_stages SET lease_expires_at=? WHERE stage_id=? AND lease_owner=?",
                (_iso(expires), stage_id, self._worker_id),
            )
            self._repo.conn.commit()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "busy" not in msg and "locked" not in msg:
                raise

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _check_cancelled(self, stage: StageRecord, now: datetime) -> bool:
        """Return ``True`` if the job has a pending cancellation command."""
        video_row = self._repo.conn.execute(
            "SELECT job_id FROM task_videos WHERE video_id=?",
            (stage.video_id,),
        ).fetchone()
        if video_row is None:
            return False
        job_id = video_row["job_id"]

        has_cancel = self._repo.conn.execute(
            "SELECT 1 FROM task_commands WHERE job_id=? AND kind='cancel' AND status='pending' LIMIT 1",
            (job_id,),
        ).fetchone()

        if has_cancel:
            now_iso = _iso(now)
            self._repo.conn.execute("BEGIN IMMEDIATE")
            self._repo.conn.execute(
                """UPDATE task_stages
                   SET status='cancelled', lease_owner=NULL,
                       lease_expires_at=NULL, updated_at=?
                   WHERE stage_id=? AND lease_owner=? AND status IN ('leased','running')
                     AND result_generation=?
                     AND EXISTS (SELECT 1 FROM task_commands
                                 WHERE job_id=? AND kind='cancel' AND status='pending')""",
                (now_iso, stage.stage_id, self._worker_id, stage.result_generation or 0, job_id),
            )
            self._repo.conn.commit()
            return True
        return False

    def _build_context(self, stage: StageRecord) -> StageContext:
        """Resolve a ``StageContext`` from the stage record and job config.

        Uses the Artifact resolver to look up the stage's exact inputs
        from ``task_artifacts`` (the database is the single source of truth).
        Does NOT inject ``prev_stage_work_dir`` or any directory-guessing
        into the config — downstream stages must read from
        ``StageContext.inputs``.
        """
        # Look up the video's job and path.
        video_row = self._repo.conn.execute(
            "SELECT job_id, path FROM task_videos WHERE video_id=?",
            (stage.video_id,),
        ).fetchone()
        if video_row is None:
            raise RuntimeError(
                f"Video {stage.video_id!r} not found for stage {stage.stage_id}"
            )
        job_id = video_row["job_id"]
        video_path = Path(video_row["path"])

        # Look up the input_key the stage was created with.
        stage_row = self._repo.conn.execute(
            "SELECT input_key FROM task_stages WHERE stage_id=?",
            (stage.stage_id,),
        ).fetchone()
        if stage_row is None:
            raise RuntimeError(f"Stage {stage.stage_id!r} not found in database")
        input_key = stage_row["input_key"]

        # Load the immutable job config snapshot (never mutated).
        job_row = self._repo.conn.execute(
            "SELECT config_json, directory FROM task_jobs WHERE job_id=?",
            (job_id,),
        ).fetchone()
        if job_row is None:
            raise RuntimeError(f"Job {job_id!r} not found for stage {stage.stage_id}")
        config = json.loads(job_row["config_json"])
        # Phase 3: Normalize config format (handles both historical
        # config_snapshot wrapper and new top-level format).
        from app.task_engine.business_config import normalize_task_config
        config = normalize_task_config(config)
        # Runtime layout metadata; keep the persisted config/hash immutable.
        config["_export_source_root"] = job_row["directory"]

        base = Path(config.get("task_work_dir", "data/task_work"))
        # v5: materialize work directories are generation-scoped so an
        # invalidated generation can never mix recovery files with the
        # current one.  g0 keeps the legacy unsuffixed path for
        # compatibility with pre-existing recovery envelopes.
        if stage.stage_name == "materialize" and stage.result_generation > 0:
            work_dir = base / stage.stage_name / stage.stage_id / f"g{stage.result_generation}"
        else:
            work_dir = base / stage.stage_name / stage.stage_id
        result_generation = stage.result_generation or 0

        # ── Resolve upstream inputs from task_artifacts (the database) ──
        from app.task_engine.artifacts import (
            build_materialize_input_envelope,
            resolve_materialize_inputs,
            resolve_stage_inputs,
            validate_materialize_envelope,
        )

        # P0-2: materialize stage uses a dedicated stage-driven resolver to
        # aggregate ALL terminal gif_clip stages (not a generic resolver).
        # The resolver raises if any SUCCEEDED clip is missing artifacts, and
        # returns an explicit zero_clip result when no gif_clip stages exist.
        if stage.stage_name == "materialize":
            mat_inputs = resolve_materialize_inputs(
                self._repo.conn, stage.video_id,
            )
            envelope = build_materialize_input_envelope(
                mat_inputs, stage.video_id,
            )
            # P1-2: defend against an unknown envelope version before handing
            # it to the subprocess (fail loudly, never silently mis-parse).
            validate_materialize_envelope(envelope)
            # Store the envelope JSON in config so the subprocess adapter
            # can write it for the stage script to read.
            config["_materialize_envelope"] = envelope

            # For the StageContext inputs, pass the raw artifact refs
            # keyed by kind (only succeeded clips have artifacts).
            inputs = dict(mat_inputs.artifacts)
        else:
            inputs = resolve_stage_inputs(
                self._repo.conn, stage.video_id, stage.stage_name,
                clip_id=stage.clip_id,
            )

        return StageContext(
            job_id=job_id,
            video_id=stage.video_id,
            video_path=video_path,
            clip_id=stage.clip_id,
            input_key=input_key,
            work_dir=work_dir,
            config=config,
            stage_id=stage.stage_id,
            inputs=inputs,
            result_generation=result_generation,
        )

    def _try_recover(self, stage: StageRecord, context: StageContext) -> bool:
        """Try to recover artifacts left by a crashed previous run.

        Returns ``True`` if valid artifacts were found and the stage was
        completed.  Returns ``False`` if no usable artifacts exist (caller
        should re-run the stage).

        Uses ``complete_stage_with_artifacts`` for atomic recovery — all
        artifacts and the stage completion happen in a single transaction.
        """
        result_file = context.work_dir / self._RESULT_FILE
        if not result_file.exists():
            return False

        try:
            with open(result_file, "r") as f:
                data = json.load(f)
        except (ValueError, OSError):
            return False

        # Validate schema_version, stage_id, stage_name.
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            return False
        if data.get("stage_id") != stage.stage_id:
            return False
        if data.get("stage_name") != stage.stage_name:
            return False

        # v5: a recovery envelope must belong to the stage's current
        # result generation.  Envelopes without generation information are
        # treated as g0; materialize generations >= 1 reject them.
        if stage.stage_name == "materialize":
            envelope_generation = data.get("generation", 0)
            if (
                isinstance(envelope_generation, bool)
                or not isinstance(envelope_generation, int)
                or envelope_generation != (stage.result_generation or 0)
            ):
                return False

        # Validate every artifact file and build ArtifactRef objects.
        from app.task_engine.fingerprints import sha256_file as _sha

        artifacts: list[ArtifactRef] = []
        if not isinstance(data.get("artifacts"), list):
            return False
        for a in data["artifacts"]:
            if not isinstance(a, dict) or not isinstance(a.get("path"), str) or not a["path"]:
                return False
            # Legacy envelopes leave owner fields blank. An explicitly
            # different owner must never be relabeled as the current job.
            if any(a.get(key) not in (None, "", expected) for key, expected in (
                ("job_id", context.job_id), ("video_id", context.video_id),
                ("stage_name", stage.stage_name), ("stage_id", stage.stage_id),
            )):
                return False
            path = Path(a["path"])
            if not path.is_file():
                return False
            try:
                actual_sha256 = _sha(path)
                if actual_sha256 != a.get("sha256"):
                    return False
                actual_size = path.stat().st_size
                if actual_size != a.get("size_bytes", 0):
                    return False
            except OSError:
                return False

            from app.task_engine.artifacts import make_artifact_id

            stage_id = a.get("stage_id") or stage.stage_id
            kind = a.get("artifact_kind") or f"{stage.stage_name}_manifest"
            artifact_id = a.get("artifact_id") or make_artifact_id(
                stage_id=stage_id,
                artifact_kind=kind,
                clip_id=a.get("clip_id", stage.clip_id),
                normalized_path=str(path),
            )

            artifacts.append(
                ArtifactRef(
                    artifact_id=artifact_id,
                    job_id=context.job_id,
                    video_id=context.video_id,
                    stage_name=stage.stage_name,
                    clip_id=a.get("clip_id", stage.clip_id),
                    path=str(path),
                    sha256=actual_sha256,
                    size_bytes=actual_size,
                    provenance_json=a.get("provenance_json", "{}"),
                    stage_id=stage_id,
                    artifact_kind=kind,
                )
            )

        # All artifacts validated — use atomic completion.
        # P0-1 (fifth-review §3): validate the persisted outcome strictly.
        # A missing outcome (legacy file) is tolerated as ``succeeded``;
        # an UNKNOWN outcome must force a re-run, never silently succeed.
        from app.task_engine.stages import normalize_outcome
        try:
            outcome = normalize_outcome(data.get("outcome"))
        except ValueError:
            return False
        attention_message = data.get("attention_message")

        # Commit via the unified helper so recovery and normal completion
        # share one status path (no second set of outcome semantics).
        try:
            self._commit_stage_result(
                stage, data["output_key"], tuple(artifacts),
                outcome, attention_message, context, recovering=True,
            )
        except (StaleResultError, LeaseOwnershipError):
            # A stale-generation result or a lost lease must END this old
            # execution.  Swallowing it as "no usable cache" would re-run
            # the adapter against the outdated context and potentially
            # re-publish files for an invalidated generation.
            raise
        except Exception:
            return False
        return True

    def _save_result(
        self, work_dir: Path, result: StageResult, stage: StageRecord
    ) -> None:
        """Persist a ``StageResult`` to the work directory for crash recovery.

        P0-1 (fifth-review §3): the outcome (and the derived attention
        message) MUST be persisted so a later ``_try_recover`` reproduces
        the same terminal status as the normal commit path - otherwise a
        crash between the result-file write and the DB commit would turn a
        ``needs_attention`` materialize into a false ``succeeded``.
        """
        work_dir.mkdir(parents=True, exist_ok=True)
        result_file = work_dir / self._RESULT_FILE

        from app.task_engine.stages import normalize_outcome
        outcome = normalize_outcome(result.outcome)
        attn_msg = None
        if outcome == "needs_attention":
            attn_msg = self._attention_message(stage, result)

        data = {
            "schema_version": 1,
            "stage_id": stage.stage_id,
            "stage_name": stage.stage_name,
            "output_key": result.output_key,
            "outcome": outcome,
            "attention_message": attn_msg,
            # v5: recovery envelopes carry the result generation so an old
            # envelope can never complete a newer generation.
            "generation": stage.result_generation or 0,
            "artifacts": [
                {
                    "artifact_id": a.artifact_id,
                    "job_id": a.job_id,
                    "video_id": a.video_id,
                    "stage_name": a.stage_name,
                    "clip_id": a.clip_id,
                    "path": a.path,
                    "sha256": a.sha256,
                    "size_bytes": a.size_bytes,
                    "provenance_json": a.provenance_json,
                    "stage_id": a.stage_id,
                    "artifact_kind": a.artifact_kind,
                }
                for a in result.artifacts
            ],
            "metrics": dict(result.metrics),
        }
        with open(result_file, "w") as f:
            json.dump(data, f)

    def _attention_message(self, stage: StageRecord, result: StageResult) -> str:
        """Derive a human-readable attention message from the stage result."""
        fc: Any = 0
        if result.metrics:
            fc = result.metrics.get("failed_count", 0)
        return f"{stage.stage_name} completed with {fc} publish failure(s)"

    def _assert_claim_current(self, stage: StageRecord) -> None:
        """Re-verify the claim immediately before running the adapter.

        Raises ``StaleResultError`` when the stage generation moved (a
        retry invalidated the materialize) and ``LeaseOwnershipError``
        when the lease is gone — both terminate this old execution via
        ``_run_stage``'s stale-execution handler.
        """
        row = self._repo.conn.execute(
            "SELECT status, lease_owner, result_generation FROM task_stages "
            "WHERE stage_id=?",
            (stage.stage_id,),
        ).fetchone()
        if row is None:
            raise LeaseOwnershipError(
                f"stage {stage.stage_id!r} vanished before execution"
            )
        current_generation = row["result_generation"] or 0
        if current_generation != (stage.result_generation or 0):
            raise StaleResultError(
                stage.stage_id,
                stage.result_generation or 0,
                current_generation,
            )
        if row["status"] not in ("leased", "running") or (
            row["lease_owner"] != self._worker_id
        ):
            raise LeaseOwnershipError(
                f"worker {self._worker_id!r} no longer holds the lease for "
                f"stage {stage.stage_id!r}"
            )

    def _commit_stage_result(
        self,
        stage: StageRecord,
        output_key: str,
        artifacts: tuple[ArtifactRef, ...],
        outcome: str,
        attention_message: str | None,
        context: StageContext,
        *,
        recovering: bool = False,
    ) -> None:
        """Commit a stage result in a single atomic transaction (P0-1).

        This is the SINGLE helper used by both the normal completion path
        and the crash-recovery path so the two can never drift in their
        status semantics again.  ``outcome`` is validated by the caller
        (already a strict ``StageOutcome``).

        For materialize stages the validated result pair is read once
        here to build the immutable snapshot payload; the repository
        performs the lease/generation checks and persists artifacts,
        snapshot, status and event atomically.
        """
        needs_attn = outcome == "needs_attention"
        msg = attention_message if needs_attn else None
        if needs_attn and not msg:
            msg = f"{stage.stage_name} completed with publish failures"
        snapshot = None
        if stage.stage_name == "materialize":
            from app.task_engine.result_snapshots import prepare_result_snapshot

            snapshot = prepare_result_snapshot(
                stage, artifacts, outcome, context=context, recovering=recovering
            )
        self._repo.complete_stage_with_artifacts(
            stage.stage_id, self._worker_id, output_key, artifacts,
            needs_attention=needs_attn, attention_message=msg,
            expected_generation=stage.result_generation or 0,
            result_snapshot=snapshot,
        )
        if snapshot is not None and not needs_attn:
            from app.task_engine.published_clip_cleanup import retire_published_gifs
            try:
                retire_published_gifs(context, snapshot)
            except Exception:
                # The publication already committed. A cleanup failure must
                # never put a successful stage through retry/fail handling.
                logging.getLogger(__name__).exception(
                    "Could not retire GIF work files for video %s", context.video_id
                )

    def _insert_artifacts(
        self, result: StageResult, context: StageContext
    ) -> None:
        """Validate all StageResult artifact files (SHA-256, size, existence).

        Unlike the old implementation, this method does NOT commit to the
        database.  The caller is responsible for calling
        ``complete_stage_with_artifacts`` which handles artifact persistence
        and stage completion in a single atomic transaction.

        Raises ValueError or OSError if any artifact fails validation.
        """
        from app.task_engine.fingerprints import sha256_file as _sha

        for art in result.artifacts:
            art_path = Path(art.path)
            if not art_path.exists():
                raise ValueError(
                    f"Artifact path does not exist: {art.path} "
                    f"(stage={art.stage_name}, artifact_id={art.artifact_id})"
                )
            try:
                actual_sha = _sha(art_path)
            except OSError as exc:
                raise OSError(
                    f"Cannot compute SHA-256 for artifact {art.path}: {exc}"
                ) from exc
            if actual_sha != art.sha256:
                raise ValueError(
                    f"SHA-256 mismatch for artifact {art.path}: "
                    f"recorded={art.sha256[:12]}... actual={actual_sha[:12]}..."
                )
            actual_size = art_path.stat().st_size
            if actual_size != art.size_bytes:
                raise ValueError(
                    f"Size mismatch for artifact {art.path}: "
                    f"recorded={art.size_bytes} actual={actual_size}"
                )

    # ------------------------------------------------------------------
    # Orchestrator integration
    # ------------------------------------------------------------------

    def _initialize_pending_jobs(self) -> int:
        """Discover videos and create stages for any ``pending`` jobs.

        Returns the number of jobs initialised (0 if none were pending).
        Legacy jobs whose directory does not exist are skipped (they will
        be handled by the API or by manual intervention).  Strict
        (tool-submitted) jobs are always initialized: a missing directory
        becomes a conditional ``needs_attention`` write with a persisted
        ``SOURCE_MISSING`` error instead of an endless pending loop.
        """
        from app.task_engine.execution_models import ERROR_INTERNAL_ERROR, ExecutionError
        from app.task_engine.orchestrator import advance_job, initialize_job
        from app.task_engine.repository import StaleInitializationError

        rows = self._repo.conn.execute(
            "SELECT job_id, directory, initialization_state FROM task_jobs "
            "WHERE status='pending' LIMIT 10"
        ).fetchall()
        if not rows:
            return 0

        count = 0
        for row in rows:
            job_id = row["job_id"]
            directory = row["directory"]
            is_strict = row["initialization_state"] == "uninitialized"
            # Skip legacy jobs whose directory does not exist — these were
            # created programmatically (e.g. in tests) and will be
            # initialised by whoever created them, or via a retry command.
            # Strict jobs must never be skipped: they carry a frozen list
            # that must be verified.
            if not is_strict and not os.path.isdir(directory):
                continue
            try:
                initialize_job(self._repo, job_id)
                advance_job(self._repo, job_id)
                count += 1
            except StaleInitializationError:
                # The job moved on mid-initialization; nothing to record.
                count += 1
            except Exception as exc:
                if is_strict:
                    # Route strict failures through the conditional write
                    # so a late observation can never overwrite a cancel.
                    try:
                        self._repo.record_initialization_error(
                            job_id,
                            ExecutionError(
                                ERROR_INTERNAL_ERROR,
                                f"strict initialization failed: {exc}",
                            ),
                        )
                    except Exception:
                        pass
                else:
                    self._repo.conn.execute(
                        "UPDATE task_jobs SET status='needs_attention', updated_at=? WHERE job_id=?",
                        (_iso(_utcnow()), job_id),
                    )
                    self._repo.conn.commit()
        return count

    def _consume_pending_commands(self) -> int:
        """Consume pending retry/cancel commands via the orchestrator.

        Finds distinct jobs with pending ``retry``/``cancel`` commands and
        delegates every transition to ``advance_job`` so retry/cancel
        semantics stay centralized.  Returns the number of jobs whose
        pending command was handled; jobs that raise are skipped and will
        be retried on a later worker iteration.
        """
        from app.task_engine.orchestrator import advance_job

        rows = self._repo.conn.execute(
            """SELECT DISTINCT job_id FROM task_commands
               WHERE kind IN ('retry', 'cancel') AND status='pending'"""
        ).fetchall()
        handled = 0
        for row in rows:
            try:
                advance_job(self._repo, row["job_id"])
            except Exception:
                continue
            handled += 1
        return handled

    def _resume_interrupted_jobs(self) -> bool:
        """Retry advancement if a worker stopped between commit and advance.

        A stage-class worker can be idle while another worker is still
        busy. Only resume jobs with no active or deferred stages.
        """
        from app.task_engine.orchestrator import advance_job

        rows = self._repo.conn.execute(
            """SELECT j.job_id FROM task_jobs j
               WHERE j.status='running' AND j.initialization_state != 'uninitialized'
                 AND EXISTS (SELECT 1 FROM task_videos v JOIN task_stages s USING(video_id)
                             WHERE v.job_id=j.job_id)
                 AND NOT EXISTS (SELECT 1 FROM task_videos v
                                 WHERE v.job_id=j.job_id AND v.status='retry_wait')
                 AND NOT EXISTS (SELECT 1 FROM task_videos v JOIN task_stages s USING(video_id)
                                 WHERE v.job_id=j.job_id
                                   AND s.status IN ('pending','leased','running','retry_wait'))
                 AND NOT EXISTS (SELECT 1 FROM task_commands c WHERE c.job_id=j.job_id
                                 AND c.status='pending' AND c.kind IN ('cancel','retry'))"""
        ).fetchall()
        progressed = False
        for row in rows:
            try:
                advance_job(self._repo, row["job_id"])
            except Exception:
                logging.getLogger(__name__).exception(
                    "Could not advance interrupted job %s", row["job_id"]
                )
                continue
            progressed = True
        return progressed

    def _run_stage(self, stage: StageRecord, now: datetime) -> bool:
        """Execute one stage: cancel check → adapter lookup → run → persist."""
        # 2. Check for a pending cancellation command for this job.
        if self._check_cancelled(stage, now):
            return True

        # 3. Look up the stage adapter.
        adapter = self._adapters.get(stage.stage_name)
        if adapter is None:
            error = StageError(
                "unknown_stage",
                f"No adapter configured for stage {stage.stage_name}",
                transient=False,
            )
            self._repo.fail_stage(stage.stage_id, self._worker_id, error)
            return True

        # 4-8. Resolve context, recover, run (with heartbeat), persist, commit.
        import threading

        context = None
        result = None
        heartbeat_stop = threading.Event()
        heartbeat_thread: threading.Thread | None = None

        # Phase 5: Per-stage lease_lost event — state does NOT leak
        # between _run_stage() calls.  The heartbeat thread and main
        # thread share ONLY this local Event, never a persisted attribute.
        lease_lost = threading.Event()

        try:
            context = self._build_context(stage)
            recovered = False
            if stage.attempt_count > 1 and self._try_recover(stage, context):
                recovered = True
                result = None  # No fresh run, but still need post-stage logic.

            if not recovered:
                # A retry/cancel may have invalidated the stage between the
                # claim and this point (clearing the lease and/or bumping
                # the generation).  The stale execution must end here —
                # running the adapter against the outdated context could
                # re-publish files for an invalidated generation.
                self._assert_claim_current(stage)
                # The original cancellation check preceded file validation.
                # A failed recovery must not republish after a new cancel.
                if stage.stage_name == "materialize" and self._check_cancelled(stage, now):
                    return True

                # Start a background heartbeat thread that uses its own SQLite
                # connection to the SAME database file as the worker.
                # The connection is created *inside* the thread to satisfy
                # SQLite's per-thread requirement.
                db_path = self._db_path
                if db_path is None:
                    row = self._repo.conn.execute(
                        "PRAGMA database_list"
                    ).fetchone()
                    db_path = row["file"] if row else ":memory:"

                lease_sec = self._lease_seconds
                heartbeat_sec = self._heartbeat_seconds

                def _heartbeat_loop() -> None:
                    import time
                    own_conn = sqlite3.connect(db_path, timeout=30)
                    own_conn.execute("PRAGMA busy_timeout=30000")
                    own_conn.row_factory = sqlite3.Row
                    try:
                        stage_id = stage.stage_id
                        while not heartbeat_stop.wait(timeout=heartbeat_sec):
                            try:
                                own_conn.execute("BEGIN IMMEDIATE")
                                cur = own_conn.execute(
                                    "UPDATE task_stages SET lease_expires_at=? "
                                    "WHERE stage_id=? AND lease_owner=?"
                                    "  AND status IN ('leased','running')",
                                    (
                                        _iso(_utcnow() + timedelta(seconds=lease_sec)),
                                        stage_id,
                                        self._worker_id,
                                    ),
                                )
                                if cur.rowcount == 0:
                                    # Stage no longer owned by us or already
                                    # terminal — stop heartbeating and notify
                                    # the main thread that the lease is lost.
                                    own_conn.commit()
                                    heartbeat_stop.set()
                                    # Phase 5: per-stage event, not self._lease_lost
                                    lease_lost.set()
                                    return
                                own_conn.commit()
                            except Exception:
                                try:
                                    own_conn.rollback()
                                except Exception:
                                    pass
                    finally:
                        own_conn.close()

                heartbeat_thread = threading.Thread(
                    target=_heartbeat_loop, daemon=True
                )
                heartbeat_thread.start()

                result = adapter.run(context)
                heartbeat_stop.set()
                if heartbeat_thread is not None:
                    heartbeat_thread.join(timeout=5)

                self._save_result(context.work_dir, result, stage)
                # Validate artifacts (file existence, SHA-256, size) outside
                # the transaction to avoid holding the SQLite write lock during I/O.
                self._insert_artifacts(result, context)
                # P1-4: Check lease before committing — if the heartbeat thread
                # detected lease loss, we must not write to a stage we no longer own.
                # Phase 5: Uses per-stage lease_lost Event, not self._lease_lost.
                if lease_lost.is_set():
                    raise RuntimeError(
                        f"Lease lost for stage {stage.stage_id} — "
                        f"another worker may have claimed it"
                    )
                # P0-1: commit via the unified helper so the normal path and
                # crash recovery share one outcome/status semantics.
                from app.task_engine.stages import normalize_outcome
                outcome = normalize_outcome(getattr(result, "outcome", "succeeded"))
                attn_msg = (
                    self._attention_message(stage, result)
                    if outcome == "needs_attention" else None
                )
                self._commit_stage_result(
                    stage, result.output_key, result.artifacts,
                    outcome, attn_msg, context,
                )
        except (StaleResultError, LeaseOwnershipError):
            # An outdated result (generation moved or the lease was
            # cleared by a retry/cancel under us) ends this old execution:
            # the current generation's state is left untouched, the
            # adapter is NOT re-run against the stale context, and nothing
            # is failed.  A fresh claim will pick up the current state.
            heartbeat_stop.set()
            return True
        except Exception as exc:
            heartbeat_stop.set()
            # P1-4: Only fail the stage if we still hold the lease.
            # Phase 5: Uses per-stage lease_lost Event.
            if not lease_lost.is_set():
                error = classify_error(exc, stage.stage_name)
                try:
                    self._repo.fail_stage(stage.stage_id, self._worker_id, error)
                except Exception:
                    pass  # Fail-safe: if fail_stage also fails, just log
            else:
                # Lease was lost — do NOT write anything to the stage.
                pass

        # After stage completes, handle post-stage actions and try to advance the job.
        try:
            self._after_stage(stage, result)
            self._try_advance_job(stage)
        except Exception:
            pass  # Non-fatal — next run_once will retry advancement.

        return True

    def _after_stage(self, stage: StageRecord, result: StageResult | None) -> None:
        """Post-stage actions after a stage completes.

        Currently a no-op: fan-out from rank_dedup to gif_clip stages is
        handled by the repository's ``ensure_clip_fanout``, which
        is called from ``advance_job`` after each stage completes.
        """
        pass

    def _try_advance_job(self, stage: StageRecord) -> None:
        """After a stage completes, advance its job (create next stages)."""
        from app.task_engine.orchestrator import advance_job

        video_row = self._repo.conn.execute(
            "SELECT job_id FROM task_videos WHERE video_id=?",
            (stage.video_id,),
        ).fetchone()
        if video_row is not None:
            advance_job(self._repo, video_row["job_id"])
