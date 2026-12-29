"""A live SQLite connection must keep packaging maintenance out."""

import gc
import sqlite3
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from app.runtime_lock import RuntimeLock, connect_database


def test_wrong_thread_close_keeps_transaction_and_maintenance_lock(tmp_path):
    conn = connect_database(tmp_path / "test.db")
    try:
        conn.execute("CREATE TABLE items(value INTEGER)")
        conn.execute("INSERT INTO items VALUES(1)")
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(sqlite3.ProgrammingError):
                pool.submit(conn.close).result(timeout=5)
        assert conn.in_transaction
        assert conn.execute("SELECT value FROM items").fetchone() == (1,)
        with pytest.raises(RuntimeError, match="maintenance"):
            with RuntimeLock(tmp_path, exclusive=True):
                pass
    finally:
        conn.close()
    conn.close()  # idempotent
    with RuntimeLock(tmp_path, exclusive=True):
        pass


def test_cross_thread_gc_releases_maintenance_and_sqlite_writer(tmp_path, recwarn):
    db = tmp_path / "test.db"

    def open_writer():
        conn = connect_database(db)
        conn.execute("BEGIN IMMEDIATE")
        return conn

    with ThreadPoolExecutor(max_workers=1) as pool:
        conn = pool.submit(open_writer).result(timeout=5)
    abandoned = weakref.ref(conn)
    with pytest.raises(RuntimeError, match="maintenance"):
        with RuntimeLock(tmp_path, exclusive=True):
            pass
    with closing(sqlite3.connect(db, timeout=0)) as other:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")

    del conn
    gc.collect()
    # Python 3.13+ may report the deliberately abandoned SQLite connection.
    # Captured ResourceWarnings can retain their source until released.
    assert not any(".gifagent-runtime.lock" in str(w.message) for w in recwarn)
    recwarn.clear()
    gc.collect()
    assert abandoned() is None
    with RuntimeLock(tmp_path, exclusive=True):
        pass
    with closing(connect_database(db, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE recovered(value INTEGER)")
        writer.commit()


def test_sqlite_transaction_context_does_not_end_connection_lifetime(tmp_path):
    with closing(connect_database(tmp_path / "test.db")) as conn:
        with conn:
            conn.execute("CREATE TABLE items(value INTEGER)")
            conn.execute("INSERT INTO items VALUES(1)")
        assert not conn.in_transaction
        with pytest.raises(RuntimeError, match="maintenance"):
            with RuntimeLock(tmp_path, exclusive=True):
                pass
    with RuntimeLock(tmp_path, exclusive=True):
        pass
