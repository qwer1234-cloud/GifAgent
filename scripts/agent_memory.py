"""Build a resumable local motion cache. Never write to the source library."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import time

import cv2
import numpy as np
from PIL import Image

from app.services.agent_memory import EDIT_DIM, MOTION_DIM
from app.services.agent_memory.dynamics import D_NAMES, E_NAMES, extract_dynamics
from app.services.agent_memory.motion_cache import VERSION, FileKey, cache_path, file_key, unpack


def describe(data: bytes) -> bytes:
    """Use actual native frame delays. A still or unknown timebase is not zero motion."""
    with Image.open(BytesIO(data), formats=["GIF", "WEBP"]) as img:
        if not 2 <= img.n_frames <= 1200 or img.width * img.height > 8_000_000:
            raise ValueError("unsupported media bounds")
        size = tuple(round(144 * v / max(img.size)) for v in img.size)
        if min(size) < 4:
            raise ValueError("unsupported aspect ratio")
        frames, delays = [], []
        for i in range(img.n_frames):
            img.seek(i)
            img.load()
            delay = img.info.get("duration", 0)
            if not isinstance(delay, int) or not 0 < delay <= 60_000:
                raise ValueError("missing frame time")
            delays.append(delay)
            frames.append(cv2.resize(np.asarray(img.convert("L")), size, interpolation=cv2.INTER_AREA))
    ends = np.cumsum(delays)
    ids = np.searchsorted(ends, np.linspace(0, ends[-1] - 1, 24), side="right")
    starts = np.r_[0, ends[:-1]] / 1000.0
    motion, edit = extract_dynamics(
        np.stack([frames[i] for i in ids]), starts[ids], float(ends[-1] / 1000.0))
    values = [motion[k] for k in D_NAMES] + [edit[k] for k in E_NAMES]
    blob = np.asarray(values, dtype="<f4").tobytes()
    if len(D_NAMES) != MOTION_DIM or len(E_NAMES) != EDIT_DIM or unpack(blob) is None:
        raise ValueError("invalid descriptor")
    return blob


def measure(key: FileKey) -> tuple[str, bytes] | None:
    try:
        if key.path.stat().st_size > 64 * 1024**2:
            return None
        data = key.path.read_bytes()
        if file_key(key.candidate_id, str(key.path)) != key:
            return None
        return hashlib.sha256(data).hexdigest(), describe(data)
    except (ValueError, OSError, EOFError, SyntaxError, IndexError, Image.DecompressionBombError, cv2.error):
        return None


def _worker() -> None:
    cv2.setNumThreads(1)


def index(library: Path, workers: int, *, refresh: bool = False) -> dict[str, int | float]:
    library = library.resolve(strict=True)
    sidecar = cache_path(library)
    if sidecar.is_symlink() or (sidecar.exists() and sidecar.samefile(library)):
        raise ValueError("cache must be a distinct local file")
    stats: Counter[str] = Counter()
    started = time.perf_counter()
    with closing(sqlite3.connect(library.as_uri() + "?mode=ro", uri=True)) as src:
        rows = src.execute("SELECT candidate_id, artifact_path FROM candidate_gifs ORDER BY candidate_id").fetchall()
    with closing(sqlite3.connect(sidecar, timeout=5)) as dst:
        tables = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and (tables != {"motion"} or
                       [r[1] for r in dst.execute("PRAGMA table_info(motion)")] !=
                       ["candidate_id", "version", "fingerprint", "sha256", "features"]):
            raise ValueError("unrecognized motion cache, refusing to write")
        dst.execute("""CREATE TABLE IF NOT EXISTS motion(
            candidate_id TEXT PRIMARY KEY, version INTEGER NOT NULL, fingerprint TEXT NOT NULL,
            sha256 TEXT NOT NULL, features BLOB NOT NULL)""")
        pending = []
        for cid, path in rows:
            key = file_key(cid, path)
            if not key:
                stats["unavailable"] += 1
                continue
            entry = dst.execute(
                "SELECT features FROM motion WHERE candidate_id=? AND version=? AND fingerprint=?",
                (cid, VERSION, key.fingerprint)).fetchone()
            if not refresh and entry and unpack(entry[0]) is not None:
                stats["reused"] += 1
                continue
            pending.append(key)
        if pending:
            with ProcessPoolExecutor(max_workers=workers, initializer=_worker) as pool:
                for offset in range(0, len(pending), 32):
                    batch = pending[offset:offset + 32]
                    results = list(pool.map(measure, batch))
                    with dst:
                        for key, result in zip(batch, results, strict=True):
                            if not result or key != file_key(key.candidate_id, str(key.path)):
                                stats["failed"] += 1
                                dst.execute("DELETE FROM motion WHERE candidate_id=? AND fingerprint=?",
                                            (key.candidate_id, key.fingerprint))
                                continue
                            dst.execute("""INSERT INTO motion(candidate_id,version,fingerprint,sha256,features)
                                           VALUES(?,?,?,?,?) ON CONFLICT(candidate_id) DO UPDATE SET
                                           version=excluded.version, fingerprint=excluded.fingerprint,
                                           sha256=excluded.sha256, features=excluded.features""",
                                        (key.candidate_id, VERSION, key.fingerprint, *result))
                            stats["indexed"] += 1
                    print(f"{offset+len(batch)}/{len(pending)}  {time.perf_counter()-started:.1f}s", flush=True)
    return dict(stats, candidates=len(rows), bytes=sidecar.stat().st_size,
                seconds=round(time.perf_counter() - started, 3))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["index"])
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=3)
    parser.add_argument("--refresh", action="store_true", help="re-read even if file metadata is unchanged")
    args = parser.parse_args()
    report = index(args.library, args.workers, refresh=args.refresh)
    print(json.dumps(report))
    return 1 if report.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
