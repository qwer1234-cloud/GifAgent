"""Opt-in task bookmarks and an explicit per-call grant for preference recall."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
import sqlite3
import time
from typing import Any

from app.task_engine.execution_models import (
    ERROR_JOB_NOT_FOUND, AccessContext, ExecutionError, JobReference,
)
from app.task_engine.execution_service import TaskExecutionService

_APPLICATION_ID = 0x47414D31  # GAM1. Never install tables in a task or library database.
_LIMIT = 50


@dataclass(frozen=True)
class PreferenceGrant:
    """The trusted host provides both a fresh connection and a finite set of allowed IDs."""

    connect: Callable[[], sqlite3.Connection]
    namespace: str
    scope_id: str
    candidate_ids: frozenset[str]
    groups: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_ids, frozenset):
            raise ValueError("candidate_ids must be an explicit frozenset")


@dataclass(frozen=True)
class AgentMemory:
    path: Path
    preferences: Callable[[AccessContext], PreferenceGrant | None] | None = None
    ttl_days: int = 30
    now_ns: Callable[[], int] = time.time_ns

    def __post_init__(self) -> None:
        if type(self.ttl_days) is not int or not 1 <= self.ttl_days <= 3650:
            raise ValueError("ttl_days must be between 1 and 3650")
        object.__setattr__(self, "path", self.path.resolve())

    @contextmanager
    def _open(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = "rwc" if write else "ro"
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=1)) as db, db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            kind = db.execute("PRAGMA application_id").fetchone()[0]
            if write and not kind and db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
                db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                db.execute("""CREATE TABLE job_memory(
                    namespace TEXT NOT NULL, job_id TEXT NOT NULL, operation_id TEXT NOT NULL,
                    touched INTEGER NOT NULL, expires INTEGER NOT NULL,
                    page_offset INTEGER, next_offset INTEGER, snapshot_id TEXT, page_updated_at TEXT,
                    PRIMARY KEY(namespace,job_id))""")
            elif kind != _APPLICATION_ID:
                raise sqlite3.DatabaseError("not an Agent memory store")
            yield db

    def record(self, access: AccessContext, ref: JobReference, data: Mapping[str, Any]) -> None:
        """Remember only a verified reference and page cursor, never inputs or result items."""
        if ref.scope_id not in access.allowed_scope_ids:
            raise ValueError("scope revoked")
        page = "result_snapshot_id" in data
        now = self.now_ns()
        expires = now + self.ttl_days * 86_400_000_000_000
        with self._open(write=True) as db:
            db.execute("DELETE FROM job_memory WHERE expires<=?", (now,))
            db.execute(
                """INSERT INTO job_memory VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(namespace,job_id) DO UPDATE SET
                   touched=excluded.touched, expires=excluded.expires,
                   operation_id=excluded.operation_id,
                   page_offset=CASE WHEN ? OR operation_id<>excluded.operation_id
                                    THEN excluded.page_offset ELSE page_offset END,
                   next_offset=CASE WHEN ? OR operation_id<>excluded.operation_id
                                    THEN excluded.next_offset ELSE next_offset END,
                   snapshot_id=CASE WHEN ? OR operation_id<>excluded.operation_id
                                    THEN excluded.snapshot_id ELSE snapshot_id END,
                   page_updated_at=CASE WHEN ? OR operation_id<>excluded.operation_id
                                        THEN excluded.page_updated_at ELSE page_updated_at END
                   WHERE job_memory.touched<=excluded.touched""",
                (access.namespace, ref.job_id, ref.operation_id, now, expires,
                 data.get("offset") if page else None, data.get("next_offset") if page else None,
                 data.get("result_snapshot_id") if data.get("results_complete") else None,
                 ref.updated_at if page else None, page, page, page, page))
            db.execute("""DELETE FROM job_memory WHERE rowid IN (
                SELECT rowid FROM job_memory WHERE namespace=?
                ORDER BY touched DESC,rowid DESC LIMIT -1 OFFSET ?)""", (access.namespace, _LIMIT))

    def recent(
        self, service: TaskExecutionService, access: AccessContext, *, limit: int,
        scope_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit <= 0 or not self.path.exists():
            return []
        with self._open(write=False) as db:
            rows = db.execute(
                """SELECT job_id,operation_id,page_offset,next_offset,snapshot_id,page_updated_at
                   FROM job_memory WHERE namespace=? AND expires>?
                   ORDER BY touched DESC,rowid DESC LIMIT ?""",
                (access.namespace, self.now_ns(), _LIMIT)).fetchall()
        items = []
        for job_id, operation, offset, next_offset, snapshot, updated in rows:
            try:
                ref = service.authorized_job(job_id, access)
            except ExecutionError as exc:
                if exc.code == ERROR_JOB_NOT_FOUND:
                    continue
                raise
            if ref.operation_id != operation or (scope_id and ref.scope_id != scope_id):
                continue
            # A stored cursor is a hint. A changed task must restart pagination.
            page = None
            if updated == ref.updated_at and snapshot and ref.job_status == "succeeded":
                # An artifact can be repaired without changing a job timestamp.
                # Recheck the actual generation and completeness before suggesting a cursor.
                try:
                    current = service.get_job_results(ref.job_id, access, limit=1)
                except ExecutionError as exc:
                    if exc.code == ERROR_JOB_NOT_FOUND:
                        continue
                    current = None
                if (current is not None and current.results_complete and current.result_snapshot_id == snapshot
                        and isinstance(offset, int) and 0 <= offset < current.total
                        and (next_offset is None or isinstance(next_offset, int)
                             and offset < next_offset < current.total)):
                    page = dict(offset=offset, next_offset=next_offset, result_snapshot_id=snapshot)
            items.append({**asdict(ref), "last_page": page})
            if len(items) >= limit:
                break
        return items

    def forget(self, access: AccessContext, ref: JobReference) -> bool:
        if ref.scope_id not in access.allowed_scope_ids or not self.path.exists():
            return False
        with self._open(write=True) as db:
            return bool(db.execute(
                "DELETE FROM job_memory WHERE namespace=? AND job_id=? AND operation_id=?",
                (access.namespace, ref.job_id, ref.operation_id)).rowcount)

    def recommend(
        self, access: AccessContext, candidate_id: str, preserve_top3: bool, limit: int,
    ) -> dict[str, Any]:
        from app.services.agent_memory.library import preview

        grant = self.preferences(access) if self.preferences else None
        if (not isinstance(grant, PreferenceGrant) or grant.namespace != access.namespace
                or grant.scope_id not in access.allowed_scope_ids
                or candidate_id not in grant.candidate_ids):
            raise LookupError("candidate unavailable")
        with closing(grant.connect()) as conn:
            report = preview(conn, candidate_id, allowed=grant.candidate_ids, groups=grant.groups,
                             preserve_top3=preserve_top3)
        result = asdict(report)
        result["total"] = len(report.suggestions)
        result["suggestions"] = result["suggestions"][:limit]
        return result
