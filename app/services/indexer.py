"""Keep the cosine FAISS index, row-to-media map and SQLite refs in sync.

The three public files retain their v1 layout. A pending publication records
the before/after digests and the vector_id whose SQL commit decides whether
to finish installing the staged files or discard them after interruption.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import faiss
import numpy as np
from numpy.typing import NDArray

from app.config import get
from app.db import get_connection

FAISS_DIR = get("paths.faiss_dir", "data/faiss")
INDEX_FILE = os.path.join(FAISS_DIR, "media_index.faiss")
ID_MAP_FILE = os.path.join(FAISS_DIR, "id_map.json")
MANIFEST_FILE = os.path.join(FAISS_DIR, "manifest.json")
EMBED_MODEL = get("embedding.text_model", "nomic-embed-text:latest")
SCHEMA_VERSION = 1

# FAISS exposes these stream adapters at runtime but omits their constructors
# from its type stubs. Keep both callbacks and the I/O overloads type-checked.
_callback_reader: Callable[[Callable[[int], bytes]], faiss.IOReader] = getattr(faiss, "PyCallbackIOReader")
_callback_writer: Callable[[Callable[[bytes], int]], faiss.IOWriter] = getattr(faiss, "PyCallbackIOWriter")


class IndexConsistencyError(RuntimeError):
    """Stop serving or extending a partial index until it can be recovered."""


def _files() -> tuple[Path, ...]:
    return Path(INDEX_FILE), Path(ID_MAP_FILE), Path(MANIFEST_FILE)


def _database_key(conn: sqlite3.Connection) -> tuple[str, int, int]:
    name = conn.execute("PRAGMA database_list").fetchone()[2]
    if not name:
        return "", 0, 0
    info = os.stat(name)
    return os.path.normcase(name), info.st_dev, info.st_ino


def _stamp(conn: sqlite3.Connection) -> tuple[Any, ...]:
    # Check open handles: Windows stat(path) may expose creation time as ctime.
    stamp: list[Any] = [_database_key(conn)]
    for path in _files():
        try:
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
            stamp.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        except FileNotFoundError:
            stamp.append(None)
    return tuple(stamp)


def _sha256(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _write_json(path: Path, obj: Any) -> str:
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(data).hexdigest()


def _journal() -> Path:
    return Path(FAISS_DIR) / ".media-index.pending.json"


def _staged(vector_id: str) -> tuple[Path, ...]:
    return tuple(p.with_name(f".{p.name}.{vector_id}.pending") for p in _files())


def _install(staged: tuple[Path | None, ...]) -> None:
    # Manifest is published last. Failure leaves the journal for the next opener.
    for src, dst in zip(staged, _files()):
        if src is not None:
            os.replace(src, dst)
    _journal().unlink()


def _recover(conn: sqlite3.Connection) -> None:
    journal = _journal()
    if not journal.exists():
        return
    record = json.loads(journal.read_bytes())
    if record["database"] != list(_database_key(conn)):
        raise IndexConsistencyError("Pending FAISS publication belongs to another library")
    vector_id = record["vector_id"]
    if not re.fullmatch(r"vec_[0-9a-f]{12}", vector_id):
        raise IndexConsistencyError("Invalid pending FAISS publication ID")
    committed = conn.execute(
        "SELECT owner_id FROM vector_refs WHERE vector_id=? AND index_name='media_index'",
        (vector_id,),
    ).fetchone()
    if committed and committed[0] != record["owner_id"]:
        raise IndexConsistencyError("Pending FAISS publication belongs to another media item")
    staged = _staged(vector_id)
    # Verify all files before touching any. Never overwrite a different generation.
    remaining: list[Path | None] = []
    for i, (src, dst) in enumerate(zip(staged, _files())):
        pending, current = _sha256(src), _sha256(dst)
        before, after = record["before"][i], record["after"][i]
        if pending is not None and pending != after:
            raise IndexConsistencyError(f"Damaged pending FAISS file: {src}")
        expected = after if committed and pending is None else before
        if current != expected:
            raise IndexConsistencyError(f"Cannot safely recover FAISS file: {dst}")
        remaining.append(src if pending is not None else None)
    if committed:
        _install(tuple(remaining))
    else:
        for path in staged:
            path.unlink(missing_ok=True)
        journal.unlink()


@contextmanager
def _locked() -> Iterator[sqlite3.Connection]:
    # A directory-local SQLite writer lease also works across Windows processes.
    # Releasing this connection or terminating the process drops the lease.
    root = Path(FAISS_DIR)
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / ".media-index.lock", timeout=30)) as gate:
        gate.execute("BEGIN IMMEDIATE")
        with closing(get_connection()) as conn:
            try:
                _recover(conn)
            except (OSError, KeyError, ValueError, TypeError, IndexError, sqlite3.Error) as exc:
                raise IndexConsistencyError(f"FAISS publication recovery failed: {exc}") from exc
            yield conn


@dataclass(frozen=True)
class _Snapshot:
    index: Any
    ids: dict[int, str]
    stamp: tuple[Any, ...]
    hashes: tuple[str | None, ...]


def _check_refs(conn: sqlite3.Connection, ids: dict[int, str], dim: int) -> None:
    owners: Counter[str] = Counter()
    for owner, owner_type, model, size in conn.execute(
        "SELECT owner_id, owner_type, embedding_model, embedding_dim "
        "FROM vector_refs WHERE index_name='media_index'"
    ):
        # Legacy rows can predate the migration that added model and dimension.
        if owner_type != "media" or model not in (None, EMBED_MODEL) or size not in (None, dim):
            raise IndexConsistencyError(f"FAISS vector metadata mismatch for media {owner}")
        owners[owner] += 1
    if owners != Counter(ids.values()):
        raise IndexConsistencyError("FAISS media IDs do not match SQLite vector_refs")


def _read(conn: sqlite3.Connection, report: dict[str, Any]) -> _Snapshot:
    stamp = _stamp(conn)
    hashes = tuple(_sha256(path) for path in _files())
    report["sql_vector_refs"] = conn.execute(
        "SELECT COUNT(*) FROM vector_refs WHERE index_name='media_index'"
    ).fetchone()[0]
    raw = json.loads(Path(ID_MAP_FILE).read_bytes()) if hashes[1] else {}
    if not isinstance(raw, dict) or not all(isinstance(v, str) and v for v in raw.values()):
        raise IndexConsistencyError("Malformed FAISS ID map")
    report["id_map_size"] = len(raw)
    if not hashes[0]:
        if hashes[1] or hashes[2] or report["sql_vector_refs"]:
            raise IndexConsistencyError("Missing FAISS index with existing metadata or SQL refs")
        return _Snapshot(faiss.IndexFlatIP(768), {}, stamp, hashes)
    if not hashes[1]:
        raise IndexConsistencyError("Missing FAISS ID map")
    if hashes[2]:
        manifest = json.loads(Path(MANIFEST_FILE).read_bytes())
        if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
            raise IndexConsistencyError("FAISS manifest schema mismatch")
        if manifest.get("embedding_model") != EMBED_MODEL:
            raise IndexConsistencyError("FAISS embedding model mismatch")
        if "index_sha256" in manifest or "id_map_sha256" in manifest:
            if (manifest.get("index_sha256"), manifest.get("id_map_sha256")) != hashes[:2]:
                raise IndexConsistencyError("FAISS index or ID map checksum mismatch")
    # Windows FAISS filename APIs can resolve UTF-8 bytes through the ANSI code
    # page and silently load a different directory than the one hashed above.
    with Path(INDEX_FILE).open("rb") as stream:
        index = faiss.read_index(_callback_reader(stream.read))
    count, dim = int(index.ntotal), int(index.d)
    report.update(faiss_ntotal=count, dim=dim)
    if index.metric_type != faiss.METRIC_INNER_PRODUCT or dim <= 0:
        raise IndexConsistencyError("Unexpected FAISS metric or dimension")
    if hashes[2] and (
        manifest.get("dim") != dim or manifest.get("vector_count") != count
        or manifest.get("index_name") != "media_index" or manifest.get("metric") != "cosine"
    ):
        raise IndexConsistencyError("FAISS manifest does not describe the stored index")
    if len(raw) != count or any(str(i) not in raw for i in range(count)):
        raise IndexConsistencyError("FAISS positions do not match the ID map")
    ids = {int(key): value for key, value in raw.items()}
    _check_refs(conn, ids, dim)
    if stamp != _stamp(conn):
        raise IndexConsistencyError("FAISS files changed during load")
    return _Snapshot(index, ids, stamp, hashes)


def _append(conn: sqlite3.Connection, old: _Snapshot, index: Any, ids: dict[int, str],
            media_id: str, vector_type: str) -> tuple[str, _Snapshot]:
    vector_id = f"vec_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    staged = _staged(vector_id)
    journal_tmp = _journal().with_suffix(f".{vector_id}.tmp")
    try:
        # Stage the large files without holding the library's SQLite write lock.
        with staged[0].open("x+b") as stream:
            faiss.write_index(index, _callback_writer(stream.write))
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            index_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        map_hash = _write_json(staged[1], ids)
        manifest_hash = _write_json(staged[2], {
            "index_name": "media_index", "embedding_model": EMBED_MODEL,
            "dim": index.d, "metric": "cosine", "created_at": now,
            "vector_count": index.ntotal, "schema_version": SCHEMA_VERSION,
            "index_sha256": index_hash, "id_map_sha256": map_hash,
        })
        hashes = (index_hash, map_hash, manifest_hash)
        _write_json(journal_tmp, {
            "vector_id": vector_id, "owner_id": media_id,
            "database": old.stamp[0], "before": old.hashes, "after": hashes,
        })
        conn.execute("BEGIN IMMEDIATE")
        _check_refs(conn, old.ids, old.index.d)
        conn.execute(
            "INSERT INTO vector_refs (vector_id, owner_type, owner_id, vector_type, "
            "index_name, created_at, embedding_model, embedding_dim) VALUES (?,?,?,?,?,?,?,?)",
            (vector_id, "media", media_id, vector_type, "media_index", now, EMBED_MODEL, index.d),
        )
        if old.stamp != _stamp(conn):
            raise IndexConsistencyError("FAISS files changed during append")
        os.replace(journal_tmp, _journal())
        conn.commit()
    except BaseException:
        conn.rollback()
        # An ambiguous commit must be resolved using the durable vector_id.
        if not _journal().exists():
            for path in (*staged, journal_tmp):
                path.unlink(missing_ok=True)
        raise
    try:
        _install(staged)
    except OSError as exc:
        raise IndexConsistencyError("SQL committed, FAISS publication pending recovery") from exc
    return vector_id, _Snapshot(index, ids, _stamp(conn), hashes)


def _cosine_row(vector: list[float]) -> NDArray[np.float32]:
    """Keep FAISS normalization for ordinary inputs, scaling extreme norms safely."""
    if any(isinstance(value, (bool, np.bool_)) for value in vector):
        raise ValueError("FAISS expects numbers, not booleans")
    raw = np.asarray(vector)
    if raw.ndim != 1 or not raw.size or raw.dtype.kind not in "iuf":
        raise ValueError("FAISS expects a non-empty numeric vector")
    with np.errstate(over="ignore", invalid="ignore"):
        row = np.array([raw], dtype=np.float32)
    peak = float(np.max(np.abs(row)))
    if not np.isfinite(peak) or peak == 0:
        raise ValueError("FAISS cosine vectors must be finite and nonzero")
    # FAISS squares in float32. A zero or infinite squared norm would make a
    # valid query orthogonal even to itself. The direction survives scaling.
    bounds = np.finfo(np.float32)
    if peak * peak < float(bounds.tiny) or peak * peak * raw.size >= float(bounds.max) / 2:
        row /= peak
    faiss.normalize_L2(row)
    return row


class MediaIndex:
    """A validated FAISS index and its matching immutable ID map."""

    def __init__(self) -> None:
        self._snapshot: _Snapshot | None = None
        with _locked() as conn:
            self._refresh(conn)

    def _refresh(self, conn: sqlite3.Connection) -> _Snapshot:
        if self._snapshot is None or self._snapshot.stamp != _stamp(conn):
            try:
                self._snapshot = _read(conn, {})
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                raise IndexConsistencyError(f"Cannot load FAISS index: {exc}") from exc
        return self._snapshot

    def add(self, vector: list[float], media_id: str, vector_type: str = "media_global") -> str:
        if not isinstance(media_id, str) or not media_id:
            raise ValueError("Expected a media ID")
        vec = _cosine_row(vector)
        with _locked() as conn:
            old = self._refresh(conn)
            if old.index.ntotal and old.index.d != vec.shape[1]:
                raise ValueError("FAISS vector dimension mismatch")
            existing = conn.execute(
                "SELECT vector_id FROM vector_refs WHERE index_name='media_index' "
                "AND owner_type='media' AND owner_id=? AND vector_type=?",
                (media_id, vector_type),
            ).fetchone()
            if existing:
                _check_refs(conn, old.ids, old.index.d)
                # The v1 map identifies only the owner. A retry is provable
                # only if every possible row for this vector type matches.
                positions = [i for i, owner in old.ids.items() if owner == media_id]
                if not positions or not all(np.array_equal(old.index.reconstruct(i), vec[0]) for i in positions):
                    if len(positions) > 1:
                        raise IndexConsistencyError(
                            "Cannot verify vector type for multiple rows in the v1 FAISS ID map"
                        )
                    raise IndexConsistencyError("Media already indexed with a different vector")
                return str(existing[0])
            index = faiss.clone_index(old.index) if old.index.ntotal else faiss.IndexFlatIP(vec.shape[1])
            ids = {**old.ids, index.ntotal: media_id}
            index.add(vec)
            vector_id, self._snapshot = _append(conn, old, index, ids, media_id, vector_type)
            return vector_id

    def search(self, vector: list[float], top_k: int = 10) -> list[dict[str, Any]]:
        with _locked() as conn:
            snapshot = self._refresh(conn)
            if snapshot.index.ntotal == 0 or top_k <= 0:
                return []
            vec = _cosine_row(vector)
            if vec.shape != (1, snapshot.index.d):
                raise ValueError("FAISS query dimension mismatch")
            distances, indices = snapshot.index.search(vec, min(top_k, snapshot.index.ntotal))
            results = []
            for dist, idx in zip(distances[0], indices[0]):
                if idx < 0:
                    continue
                media_id = snapshot.ids[int(idx)]
                if not conn.execute(
                    "SELECT 1 FROM vector_refs WHERE owner_type='media' AND owner_id=? "
                    "AND index_name='media_index'", (media_id,),
                ).fetchone():
                    raise IndexConsistencyError(f"Missing SQLite vector reference for {media_id}")
                row = conn.execute(
                    """SELECT m.file_path, m.film, a.summary, a.emotional_core, a.tags_json
                       FROM media m LEFT JOIN annotations a ON m.media_id = a.media_id
                       WHERE m.media_id = ?""",
                    (media_id,),
                ).fetchone()
                if row:
                    results.append({
                        "media_id": media_id, "score": float(dist),
                        "film": row["film"], "summary": row["summary"],
                        "emotional_core": row["emotional_core"],
                        "tags": json.loads(row["tags_json"]) if row["tags_json"] else [],
                        "file_path": row["file_path"],
                    })
            return results

    @property
    def index(self) -> Any:
        with _locked() as conn:
            return self._refresh(conn).index

    @property
    def count(self) -> int:
        return int(self.index.ntotal)

    @property
    def dim(self) -> int:
        return int(self.index.d)


_media_index: MediaIndex | None = None
_singleton_lock = threading.Lock()


def get_index() -> MediaIndex:
    global _media_index
    with _singleton_lock:
        if _media_index is None:
            _media_index = MediaIndex()
        return _media_index


def verify_index() -> dict[str, Any]:
    """Inspect all persisted artifacts independently of a cached singleton."""
    result: dict[str, Any] = {
        "ok": False, "faiss_ntotal": 0, "id_map_size": 0, "sql_vector_refs": 0,
        "embedding_model": EMBED_MODEL, "dim": 768, "errors": [],
    }
    try:
        with _locked() as conn:
            _read(conn, result)
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
        result["errors"].append(str(exc))
    else:
        result["ok"] = True
    return result


def index_all_annotated() -> dict[str, int]:
    from app.services.embedding import compute_media_embedding

    idx = get_index()
    with _locked() as conn:
        snapshot = idx._refresh(conn)
        _check_refs(conn, snapshot.ids, snapshot.index.d)
        rows = conn.execute(
            """SELECT DISTINCT m.media_id FROM media m
               INNER JOIN annotations a ON m.media_id = a.media_id
               INNER JOIN frames f ON m.media_id = f.media_id
               WHERE m.media_id NOT IN (
                   SELECT owner_id FROM vector_refs
                   WHERE vector_type = 'media_global' AND index_name = 'media_index'
               )"""
        ).fetchall()
    stats = {"total": len(rows), "indexed": 0, "failed": 0}
    for row in rows:
        try:
            emb = compute_media_embedding(row["media_id"])
            if emb:
                idx.add(emb, row["media_id"], "media_global")
                stats["indexed"] += 1
            else:
                stats["failed"] += 1
        except IndexConsistencyError:
            raise
        except Exception:
            stats["failed"] += 1
    return stats
