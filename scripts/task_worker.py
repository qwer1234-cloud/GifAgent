#!/usr/bin/env python3
"""CLI entry point for a single-writer task worker process.

Usage
-----
    python scripts/task_worker.py [--worker-id ID] [--db PATH]
        [--once] [--poll SECONDS]
        [--max-attempts N] [--base-delay SECONDS] [--max-delay SECONDS]

When ``--once`` is given the worker processes a single stage and exits
with status 0 (work done) or 1 (idle).  Without ``--once`` the worker
drains all available stages and exits.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import sys
import threading
import time
import uuid
from pathlib import Path

# Ensure the project root is on sys.path so that ``from app…`` works when
# the script is invoked directly (not via ``uv run``).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.task_engine import (
    CPU_STAGES,
    GPU_STAGES,
    RetryPolicy,
    TaskRepository,
    TaskWorker,
    connect_task_db,
)
from app.task_engine.worker_setup import (
    build_adapters as _build_adapters,
    stage_worker_counts as _stage_worker_counts,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the GIF task worker")
    parser.add_argument(
        "--worker-id",
        default=None,
        help="Unique worker identifier (auto-generated if omitted)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to the task database (default: $GIFAGENT_TASK_DB or data/task_state.db)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process a single stage and exit",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=1.0,
        help="Poll interval in seconds (unused in drain mode, reserved for future use)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=3,
        help="Maximum retry attempts for transient errors",
    )
    parser.add_argument(
        "--base-delay",
        type=int,
        default=5,
        help="Base back-off delay in seconds",
    )
    parser.add_argument(
        "--max-delay",
        type=int,
        default=300,
        help="Maximum back-off delay in seconds",
    )
    parser.add_argument(
        "--lease-seconds",
        type=int,
        default=90,
        help="Duration (seconds) a claimed stage remains leased (default: 90)",
    )
    parser.add_argument(
        "--heartbeat-seconds",
        type=int,
        default=None,
        help="Interval (seconds) between lease-renewal heartbeats "
             "(default: max(1, lease_seconds // 3))",
    )
    args = parser.parse_args()

    worker_id = args.worker_id or f"worker-{uuid.uuid4().hex[:8]}"
    db_path = args.db or os.environ.get("GIFAGENT_TASK_DB", "data/task_state.db")

    # P1-4: Validate heartbeat < lease relationship.
    lease_sec = max(1, args.lease_seconds)
    hb_sec = args.heartbeat_seconds or max(1, lease_sec // 3)
    if hb_sec >= lease_sec:
        print(
            f"ERROR: heartbeat_seconds ({hb_sec}) must be less than "
            f"lease_seconds ({lease_sec})",
            file=sys.stderr,
        )
        sys.exit(1)

    retry = RetryPolicy(
        max_attempts=args.max_attempts,
        base_delay_seconds=args.base_delay,
        max_delay_seconds=args.max_delay,
    )

    gpu_n, cpu_n = (1, 1) if args.once else _stage_worker_counts()
    if gpu_n == 1 and cpu_n == 1:
        with closing(connect_task_db(db_path)) as conn:
            worker = TaskWorker(
                TaskRepository(conn), worker_id, _build_adapters(), retry,
                lease_seconds=lease_sec, heartbeat_seconds=hb_sec, db_path=db_path,
            )
            if args.once:
                sys.exit(0 if worker.run_once() else 1)
            count = worker.drain()
            print(f"Processed {count} stages.")
            return

    total = _drain_class_workers(
        db_path,
        retry=retry,
        lease_sec=lease_sec,
        hb_sec=hb_sec,
        gpu_n=gpu_n,
        cpu_n=cpu_n,
        worker_id=worker_id,
    )
    print(f"Processed {total} stages.")
    sys.exit(0)


def _drain_class_workers(
    db_path: str,
    *,
    retry: RetryPolicy,
    lease_sec: int,
    hb_sec: int,
    gpu_n: int,
    cpu_n: int,
    worker_id: str,
) -> int:
    """Drain only after every pool observed idle since the last completed action."""
    # Finish first-run migrations before independent worker connections race to open.
    connect_task_db(db_path).close()
    workers = [
        (f"{worker_id}-{kind}-{i}", stages)
        for kind, size, stages in (("gpu", gpu_n, GPU_STAGES), ("cpu", cpu_n, CPU_STAGES))
        for i in range(size)
    ]
    condition = threading.Condition()
    idle: set[str] = set()
    stopped = False
    # Initialization, commands and recovery can make other pools runnable.
    # Wake them on every such action, but report only real stage claims.
    progress = 0
    last_work = time.monotonic()

    def _loop(wid: str, names: tuple[str, ...]) -> int:
        nonlocal stopped, progress, last_work
        try:
            with closing(connect_task_db(db_path)) as conn:
                worker = TaskWorker(
                    TaskRepository(conn), wid, _build_adapters(), retry,
                    lease_seconds=lease_sec, heartbeat_seconds=hb_sec,
                    db_path=db_path, stage_names=names,
                )
                while True:
                    with condition:
                        if stopped:
                            return worker.stage_claims
                        idle.discard(wid)
                        generation = progress
                    worked = worker.run_once()
                    with condition:
                        if worked:
                            progress += 1
                            idle.clear()
                            last_work = time.monotonic()
                            condition.notify_all()
                        elif generation == progress:
                            idle.add(wid)
                            # A running stage may enqueue work in another class.
                            # After the grace period, park until the last worker reports.
                            quiet = time.monotonic() - last_work >= 2.0
                            if quiet and len(idle) == len(workers):
                                stopped = True
                                condition.notify_all()
                                return worker.stage_claims
                            condition.wait_for(
                                lambda: stopped or progress != generation,
                                timeout=None if quiet else 0.2,
                            )
        except BaseException:
            with condition:
                stopped = True
                condition.notify_all()
            raise

    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        try:
            futures = [pool.submit(_loop, wid, names) for wid, names in workers]
            return sum(future.result() for future in futures)
        finally:
            # A failed thread launch or interrupt must release already parked workers.
            with condition:
                stopped = True
                condition.notify_all()


if __name__ == "__main__":
    main()
