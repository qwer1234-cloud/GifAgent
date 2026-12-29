"""Offline, catalog-only task preflight. Run with -B -m scripts.inspect_task_recovery --db FILE."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import ntpath
from pathlib import Path
import re
import sqlite3
from typing import Any

from app.task_engine.artifacts.kinds import STAGE_INPUT_KINDS, _INPUT_PRODUCER
from app.task_engine.execution_models import ExecutionError
from app.task_engine.result_reader import MAX_JOB_SNAPSHOT_BYTES
from app.task_engine.result_snapshots import MAX_SNAPSHOT_JSON_BYTES, validate_materialize_result_pair
from scripts.offline_database import Blocked, readonly_database, require_tables


_COLUMNS = {
    "task_jobs": "job_id status",
    "task_videos": "job_id video_id status path",
    "task_stages": "stage_id video_id stage_name clip_id status lease_expires_at retry_at",
    "task_artifacts": "job_id video_id stage_id stage_name clip_id artifact_kind path",
    "task_commands": "job_id status kind",
}
_SNAPSHOTS = "task_result_snapshots"
_SNAPSHOT_FIELDS = ("stage_id generation job_id video_id result_bytes result_size result_sha256 "
                    "manifest_bytes manifest_size manifest_sha256 format_version outcome")


def _layout(db: sqlite3.Connection) -> int:
    fields = require_tables(
        db, {**_COLUMNS, _SNAPSHOTS: _SNAPSHOT_FIELDS}, optional=frozenset({_SNAPSHOTS}),
    )
    v5 = [_SNAPSHOTS in fields, "initialization_state" in fields["task_jobs"],
          "result_generation" in fields["task_stages"]]
    if any(v5) and not all(v5):
        raise Blocked("incomplete_v5_layout")

    return 5 if all(v5) else 4


def _identifier(value: str) -> str:
    if re.fullmatch("[a-fA-F0-9]{32}", value):
        return value
    return "hash-" + hashlib.sha256(value.encode()).hexdigest()[:16]


_ACTIVE = {"pending", "retry_wait", "leased", "running"}
_TERMINAL = {"succeeded", "needs_attention", "cancelled", "failed"}


def _status(value: str) -> str:
    return value if value in _ACTIVE or value in _TERMINAL else "unknown"


def _queue(stage: sqlite3.Row, now: datetime) -> str:
    status = _status(stage["status"])
    if status not in {"retry_wait", "leased", "running"}:
        return status
    retry = status == "retry_wait"
    try:
        stamp = datetime.fromisoformat(stage["retry_at" if retry else "lease_expires_at"])
        due = stamp <= now
    except (TypeError, ValueError, OverflowError):
        return "invalid_retry_time" if retry else "invalid_lease_time"
    if retry:
        return "retry_due" if due else "retry_wait"
    return "lease_expired" if due else "lease_active"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON key")
    return data


def _reject_constant(_: str) -> None:
    raise ValueError("non-JSON number")


def _snapshot(
    db: sqlite3.Connection, video: dict[str, Any], stage: sqlite3.Row, remaining: int, issues: set[str],
) -> tuple[str, int]:
    """Validate only the current pair, never the file-based legacy fallback."""
    key = stage["stage_id"], stage["result_generation"]
    row = db.execute(
        "SELECT job_id,video_id,result_size,manifest_size,result_sha256,manifest_sha256,format_version,outcome,"
        "length(result_bytes) AS nr,length(manifest_bytes) AS nm "
        "FROM task_result_snapshots WHERE stage_id=? AND generation=?", key,
    ).fetchone()
    if row is None:
        return "missing", 0
    if (row["job_id"], row["video_id"]) != (video["job_id"], video["video_id"]):
        return "owner_mismatch", 0
    if row["outcome"] != stage["status"]:
        return "invalid_outcome", 0
    sizes = row["nr"], row["nm"]
    if sizes != (row["result_size"], row["manifest_size"]) or not all(sizes):
        return "invalid_size", 0
    if max(sizes) > MAX_SNAPSHOT_JSON_BYTES or sum(sizes) > remaining:
        return "size_limit", 0
    # Invalid data also consumes the per-job read budget once fetched.
    size_read = sum(sizes)
    blobs = db.execute(
        "SELECT result_bytes,manifest_bytes FROM task_result_snapshots "
        "WHERE stage_id=? AND generation=?", key,
    ).fetchone()
    for data, size, digest in zip(blobs, sizes, (row["result_sha256"], row["manifest_sha256"])):
        if not isinstance(data, bytes) or len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            return "invalid_hash", size_read
    try:
        result, manifest = (
            json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
            for data in blobs
        )
        if not isinstance(result, dict) or not isinstance(manifest, dict):
            return "invalid_json", size_read
        # The runtime reader tolerates missing legacy fields. A diagnostic
        # must not certify unknown formats or counts it cannot substantiate.
        for doc in (result, manifest):
            if "schema_version" in doc:
                version = doc["schema_version"]
                if type(version) is not int or version != 1:
                    return "invalid_format", size_read
            if "stage" in doc and doc["stage"] != "materialize":
                return "invalid_json", size_read
        for field in ("failed", "cancelled"):
            if field not in result and manifest.get(f"{field}_count") == 0:
                continue
            if not isinstance(result.get(field), list):
                return "invalid_json", size_read
        # With no frozen export root the shared validator performs no path
        # checks. Keep even abspath() from receiving an untrusted media path.
        if isinstance(result.get("succeeded"), list):
            for entry in result["succeeded"]:
                if isinstance(entry, dict):
                    entry.pop("formal_path", None)
        if validate_materialize_result_pair(result, manifest) != row["format_version"]:
            return "invalid_format", size_read
    except (ValueError, TypeError, OverflowError, RecursionError, ExecutionError):
        return "invalid_json", size_read
    owner = result.get("video_path") or result.get("video")
    if not isinstance(owner, str) or not owner.strip():
        issues.add("snapshot_source_unknown")
    elif ntpath.normcase(ntpath.normpath(owner)) != ntpath.normcase(ntpath.normpath(video["path"])):
        issues.add("snapshot_source_differs")
    return "verified", size_read


def _inspect_video(
    db: sqlite3.Connection, video: dict[str, Any], stages: list[sqlite3.Row],
    marked: dict[str | None, set[str]], modern: bool, remaining: int, now: datetime,
) -> tuple[dict[str, Any], int]:
    issues: set[str] = set()
    counts: Counter[str] = Counter()
    publications = []
    clips = []
    ranked = False
    rank_finished = False
    for stage in stages:
        name = stage["stage_name"]
        if name not in STAGE_INPUT_KINDS:
            name = "unknown"
        counts[f"{name}.{_queue(stage, now)}"] += 1
        if name == "materialize":
            publications.append(stage)
        elif name == "gif_clip":
            clips.append(stage)
        elif name == "rank_dedup":
            ranked = True
            rank_finished |= stage["status"] == "succeeded"
        if stage["status"] in _ACTIVE and name != "materialize":
            for kind in STAGE_INPUT_KINDS.get(name, ()):
                if kind not in marked[None]:
                    issues.add("missing_" + kind)

    state, size = "no_materialize", 0
    if not publications and rank_finished and video["status"] in _ACTIVE:
        if "rank_dedup_manifest" not in marked[None]:
            issues.add("missing_rank_dedup_manifest")
    if len(publications) > 1:
        state = "ambiguous_materialize"
    elif publications:
        stage = publications[0]
        if stage["status"] in ("succeeded", "needs_attention"):
            state, size = _snapshot(db, video, stage, remaining, issues) if modern else ("missing", 0)
            if state == "missing" and video["legacy"]:
                state = "legacy_external_unchecked" if "result" in marked[None] else "legacy_no_result"
        else:
            state = "hidden"
        if stage["status"] in _ACTIVE:
            if (ranked or not clips) and "rank_dedup_manifest" not in marked[None]:
                issues.add("missing_rank_dedup_manifest")
            for clip in clips:
                if clip["status"] == "succeeded":
                    for kind in STAGE_INPUT_KINDS["materialize"]:
                        if kind not in marked[clip["stage_id"]]:
                            issues.add("missing_" + kind)
    return {
        "video": _identifier(video["video_id"]), "status": _status(video["status"]),
        "snapshot": state, "stages": dict(counts), "issues": sorted(issues),
    }, size


def _read(db: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    layout = _layout(db)
    init = "initialization_state" if layout == 5 else "'legacy'"
    jobs = {
        row["job_id"]: {
            "job": _identifier(row["job_id"]), "status": _status(row["status"]),
            "legacy": row["init"] == "legacy", "commands": [], "videos": [],
        }
        for row in db.execute(f"SELECT job_id,status,{init} AS init FROM task_jobs")
    }
    for job_id, kind in db.execute("SELECT job_id,kind FROM task_commands WHERE status='pending'"):
        jobs[job_id]["commands"].append(kind if kind in {"cancel", "retry"} else "other")
    stages = defaultdict(list)
    gen = "result_generation" if layout == 5 else "0 AS result_generation"
    for row in db.execute(
        f"SELECT stage_id,video_id,stage_name,status,clip_id,retry_at,lease_expires_at,{gen} FROM task_stages"
    ):
        stages[row["video_id"]].append(row)
    registrations: defaultdict[str, defaultdict[str | None, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for video_id, stage_id, name, kind in db.execute(
        "SELECT DISTINCT s.video_id,s.stage_id,s.stage_name,a.artifact_kind "
        "FROM task_stages s JOIN task_artifacts a ON a.stage_id=s.stage_id "
        "JOIN task_videos v ON v.video_id=s.video_id "
        "WHERE s.status='succeeded' AND a.stage_name=s.stage_name AND a.video_id=s.video_id "
        "AND a.job_id=v.job_id AND a.path<>'' "
        "AND (s.stage_name!='gif_clip' OR a.clip_id=s.clip_id)"
    ):
        if _INPUT_PRODUCER.get(kind) == name or (name == "materialize" and kind == "result"):
            registrations[video_id][None].add(kind)
            registrations[video_id][stage_id].add(kind)
    used: Counter[str] = Counter()
    for video in db.execute("SELECT job_id,video_id,status,path FROM task_videos ORDER BY path"):
        jid, vid = video["job_id"], video["video_id"]
        job = jobs[jid]
        view, size = _inspect_video(
            db, {**video, "legacy": job["legacy"]}, stages.pop(vid, []), registrations[vid],
            layout == 5, MAX_JOB_SNAPSHOT_BYTES - used[jid], now,
        )
        used[jid] += size
        job["videos"].append(view)
    if stages:
        raise Blocked("orphan_stages")
    return {"inspection": "complete", "scope": "database_only", "layout": layout,
            "at_utc": now.isoformat(), "jobs": list(jobs.values())}


def inspect_database(path: Path) -> dict[str, Any]:
    try:
        with readonly_database(path, max_row_bytes=2 * MAX_SNAPSHOT_JSON_BYTES + 65536) as db:
            report = _read(db, datetime.now(timezone.utc))
        return report
    except Blocked as exc:
        reason = str(exc)
    except OSError:
        reason = "missing_locked_or_unreadable"
    except (sqlite3.Error, KeyError, TypeError, ValueError, OverflowError):
        reason = "unreadable_or_inconsistent_database"
    return {"inspection": "blocked", "reason": reason}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True, help="Explicit offline task database file")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args(argv)
    report = inspect_database(args.db)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    elif report["inspection"] == "blocked":
        print("Inspection blocked:", report["reason"])
    else:
        print("Database only; files not checked. Layout:", report["layout"], report["at_utc"])
        for job in report["jobs"]:
            print(job["job"], job["status"], "legacy" if job["legacy"] else "strict", job["commands"])
            for video in job["videos"]:
                print(" ", video["video"], video["status"], video["snapshot"], video["stages"], video["issues"])
    return 0 if report["inspection"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
