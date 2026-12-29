"""Read optional, versioned motion measurements without touching the library."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sqlite3
from stat import S_ISREG

import numpy as np
from numpy.typing import NDArray

from app.services.agent_memory import EDIT_DIM, MOTION_DIM
from app.services.workbench_reads import id_batches

VERSION = 1
FEATURE_BYTES = 4 * (MOTION_DIM + EDIT_DIM)


@dataclass(frozen=True)
class FileKey:
    candidate_id: str
    fingerprint: str
    path: Path


def file_key(candidate_id: str, path: str | None) -> FileKey | None:
    if not path or path.startswith(("//", "\\\\")):
        return None
    try:
        file = Path(path)
        if file.suffix.lower() not in {".gif", ".webp"}:
            return None
        info = file.stat()
        if not S_ISREG(info.st_mode):
            return None
        metadata = (os.path.normcase(str(file.absolute())), info.st_size, info.st_mtime_ns,
                    info.st_dev, info.st_ino)
        return FileKey(candidate_id, hashlib.sha256(repr(metadata).encode()).hexdigest(), file)
    except (OSError, ValueError, OverflowError):
        return None


def cache_path(library: Path) -> Path:
    return library.with_name(library.name + ".agent-motion.sqlite3")


def unpack(blob: bytes) -> NDArray[np.float32] | None:
    if not isinstance(blob, bytes) or len(blob) != FEATURE_BYTES:
        return None
    row = np.frombuffer(blob, dtype="<f4")
    if not np.isfinite(row).all() or float(np.max(np.abs(row))) > 1e6:
        return None
    return np.asarray(row, dtype=np.float32)


def read_motion(
    conn: sqlite3.Connection, items: Iterable[tuple[str, str | None]],
) -> tuple[dict[str, NDArray[np.float32]], str]:
    """No file creation, no decoding on a workbench request. Recheck file metadata."""
    result: dict[str, NDArray[np.float32]] = {}
    try:
        filename = conn.execute("PRAGMA database_list").fetchone()[2]
        if not filename:
            return result, "absent"
        path = cache_path(Path(filename))
        if path.is_symlink():
            return result, "unavailable"
        if not path.is_file():
            return result, "absent"
        paths = dict(items)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as cache:
            for marks, batch in id_batches(cache, list(paths), reserved=1):
                rows = cache.execute(
                    f"""SELECT candidate_id, fingerprint, features FROM motion
                        WHERE version=? AND candidate_id IN ({marks})""", (VERSION, *batch))
                for cid, fingerprint, blob in rows:
                    key = file_key(cid, paths[cid])
                    if key and key.fingerprint == fingerprint and (vector := unpack(blob)) is not None:
                        result[cid] = vector
        return result, ("ready" if len(result) == len(paths) else "partial")
    except (OSError, sqlite3.Error, ValueError):
        return {}, "unavailable"
