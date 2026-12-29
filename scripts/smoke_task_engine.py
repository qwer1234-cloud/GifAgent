#!/usr/bin/env python3
"""Exercise source task-engine leases, restart recovery and cancellation.

    uv run python scripts/smoke_task_engine.py --data-dir <dir> --interruptions 2
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))


def _require_safe_data_dir(data_dir: str) -> Path:
    resolved = Path(data_dir).resolve()
    for root in (_ROOT, Path.cwd()):
        for name in ("data", "dist/GifAgentUI/data"):
            if resolved.is_relative_to((root / name).resolve()):
                print(f"Refusing to use a production data directory: {resolved}", file=sys.stderr)
                sys.exit(2)
    return resolved


def _run_smoke(work: Path, interruptions: int) -> None:
    from app.task_engine import (
        CreateJob, LeaseOwnershipError, TaskRepository, advance_job,
        connect_task_db,
    )
    from app.task_engine.orchestrator import initialize_job

    db = work / "task_state.db"
    video = work / "smoke_test_video.mp4"
    video.write_bytes(b"synthetic discovery input")
    now = datetime.now(timezone.utc)
    with closing(connect_task_db(db)) as conn:
        repo = TaskRepository(conn)
        job = repo.create_job(CreateJob(str(work), "{}", extensions=".mp4"))
        initialize_job(repo, job.job_id)
        owner = "worker-0"
        stage = repo.claim_stage(owner, now, lease_seconds=30)
        if stage is None or stage.stage_name != "discover":
            raise RuntimeError("Expected one discover stage")
        print(f"[ok] created job {job.job_id} and claimed discover")

    # Simulate a worker exiting after its claim. Reopen the actual database
    # and advance the claim clock deterministically instead of sleeping.
    for attempt in range(1, interruptions + 1):
        with closing(connect_task_db(db)) as conn:
            repo = TaskRepository(conn)
            replacement = f"worker-{attempt}"
            if repo.claim_stage(replacement, now + timedelta(seconds=29)) is not None:
                raise RuntimeError("Reclaimed a live lease")
            now += timedelta(seconds=31)
            reclaimed = repo.claim_stage(replacement, now, lease_seconds=30)
            if (reclaimed is None or reclaimed.stage_id != stage.stage_id
                    or reclaimed.attempt_count != attempt + 1):
                raise RuntimeError("Failed to recover the original discover stage")
            try:
                repo.complete_stage(stage.stage_id, owner, "stale")
            except LeaseOwnershipError:
                pass
            else:
                raise RuntimeError("The previous worker committed after losing its lease")
            owner = replacement
            print(f"[ok] reclaimed discover after interruption {attempt}")

    with closing(connect_task_db(db)) as conn:
        repo = TaskRepository(conn)
        repo.complete_stage(stage.stage_id, owner, "smoke:discover")
        advance_job(repo, job.job_id)
        successor = repo.claim_stage(owner, now)
        if (successor is None or successor.stage_name != "sample"
                or successor.video_id != stage.video_id):
            raise RuntimeError("Discovery did not advance to sample")
        print("[ok] completed discover and claimed sample")
        repo.append_command(job.job_id, "cancel", {})
        if advance_job(repo, job.job_id) != "cancelled":
            raise RuntimeError("Cancellation failed")
        if repo.claim_stage(owner, now + timedelta(hours=1)) is not None:
            raise RuntimeError("Cancelled work was reclaimed")
        print(f"[ok] cancelled job {job.job_id}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Smoke test for GifAgent task engine"
    )
    parser.add_argument(
        "--exe",
        help="Legacy option, ignored by this source-only smoke test",
    )
    parser.add_argument(
        "--data-dir", required=True,
        help="Temporary directory for smoke test data "
             "(must NOT be the production data directory)",
    )
    parser.add_argument(
        "--interruptions", type=int, default=0,
        help="Number of simulated interruptions to inject (default: 0)",
    )
    args = parser.parse_args()

    if args.interruptions < 0:
        parser.error("--interruptions must be non-negative")
    if args.exe:
        print("--exe ignored: testing source code only", file=sys.stderr)
    data_dir = _require_safe_data_dir(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=data_dir, prefix="gifagent-smoke-") as work:
        _run_smoke(Path(work), args.interruptions)


if __name__ == "__main__":
    main()
