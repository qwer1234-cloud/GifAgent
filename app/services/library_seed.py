"""Install the first library snapshot without replacing an existing database."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time

from app.runtime_lock import RuntimeLock


def _vacant(target: Path) -> bool:
    if target.exists():
        return False
    if target.is_symlink() or any(
        os.path.lexists(str(target) + ext) for ext in ("-wal", "-shm", "-journal")
    ):
        raise RuntimeError(f"Check for an interrupted recovery before creating {target}")
    return True


def seed_library(source: Path, target: Path) -> bool:
    """Read committed rows, including WAL frames, and publish only a checked snapshot."""
    if not _vacant(target) or not source.is_file():
        return False
    with RuntimeLock(source.parent), RuntimeLock(target.parent), TemporaryDirectory(
        dir=target.parent, prefix=".seed-"
    ) as tmp:
        snapshot = Path(tmp) / target.name
        uri = source.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(snapshot)) as dst:
            # A fixed read transaction prevents busy writers restarting a long backup.
            src.execute("BEGIN")
            src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            last_progress = time.monotonic()

            def progress(status: int, remaining: int, total: int) -> None:
                nonlocal last_progress
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    if time.monotonic() - last_progress > 30:
                        raise TimeoutError(f"Timed out waiting for {source}")
                else:
                    last_progress = time.monotonic()

            src.backup(dst, pages=1024, progress=progress)
            if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("Library snapshot failed quick_check")
        if not _vacant(target):
            return False
        # Windows rename fails on an existing target. POSIX rename would overwrite it.
        try:
            if os.name == "nt":
                os.rename(snapshot, target)
            else:
                os.link(snapshot, target)
        except FileExistsError:
            return False
        return True
