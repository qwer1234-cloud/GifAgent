"""Bounded SQLite reads for library search and smart collections."""
from __future__ import annotations

from collections.abc import Iterator, Sequence
import sqlite3

import numpy as np
from numpy.typing import NDArray

from app.services.preference_schema import CLIP_COVERAGE_FILTER
from app.services.preference_types import REQUIRED_EMBEDDING_DIM, REQUIRED_EMBEDDING_MODEL


# Shared metadata gate for index coverage and actual candidate reads. Values
# still need a finite check when the selected vectors are decoded.
CLIP_FILTER = f"{CLIP_COVERAGE_FILTER} AND embedding_model=? AND embedding_dim=?"


def id_batches(
    conn: sqlite3.Connection, ids: Sequence[str], *, reserved: int = 0,
) -> Iterator[tuple[str, Sequence[str]]]:
    """Keep room for non-ID parameters even on a connection with a lower limit."""
    size = min(512, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - reserved)
    if size < 1:
        raise sqlite3.OperationalError("SQLite parameter limit too low for a candidate ID")
    for start in range(0, len(ids), size):
        batch = ids[start:start + size]
        yield ",".join("?" for _ in batch), batch


def clip_vectors(
    conn: sqlite3.Connection, ids: Sequence[str],
) -> Iterator[tuple[str, NDArray[np.float32]]]:
    """Exclude immutable scoring evidence and vectors from incompatible models."""
    for placeholders, batch in id_batches(conn, ids, reserved=2):
        rows = conn.execute(
            f"""SELECT candidate_id, vector_blob FROM candidate_vectors
                WHERE {CLIP_FILTER}
                  AND candidate_id IN ({placeholders})""",
            (REQUIRED_EMBEDDING_MODEL, REQUIRED_EMBEDDING_DIM, *batch),
        )
        for cid, blob in rows:
            vector = np.frombuffer(blob, dtype=np.float32)
            if np.isfinite(vector).all():
                yield cid, vector
