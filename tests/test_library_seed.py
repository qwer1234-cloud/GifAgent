"""First-run copies must include committed WAL frames without clobbering a library."""
from contextlib import closing
import sqlite3

import pytest

from app.ui.launcher import _link_data_files


@pytest.fixture
def libraries(tmp_path):
    src = tmp_path / "源库 #1" / "library.db"
    dst = tmp_path / "installed" / "data" / "library.db"
    src.parent.mkdir()
    dst.parent.mkdir(parents=True)
    return src, dst


def seed(src, dst):
    _link_data_files(str(dst.parent.parent), str(dst.parent), str(src.parent))


def test_first_run_sees_committed_wal_but_not_open_transaction(libraries):
    src, dst = libraries
    with closing(sqlite3.connect(src)) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("PRAGMA wal_autocheckpoint=0")
        source.execute("CREATE TABLE events(id INTEGER PRIMARY KEY)")
        source.execute("INSERT INTO events VALUES(1)")
        source.commit()
        source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        source.execute("INSERT INTO events VALUES(2)")
        source.commit()
        source.execute("INSERT INTO events VALUES(3)")
        seed(src, dst)
        assert source.in_transaction
        assert source.execute("SELECT * FROM events ORDER BY id").fetchall() == [(1,), (2,), (3,)]
        with closing(sqlite3.connect(dst)) as installed:
            assert installed.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert installed.execute("SELECT * FROM events ORDER BY id").fetchall() == [(1,), (2,)]


@pytest.mark.parametrize(("frozen", "parent", "expected"), [
    (False, "code", False), (True, "other", False), (True, "dist", True),
])
def test_only_packaged_dist_uses_the_parent_library(tmp_path, monkeypatch, frozen, parent, expected):
    from app.ui import launcher

    (tmp_path / "data").mkdir()
    with closing(sqlite3.connect(tmp_path / "data/library.db")) as db:
        db.execute("CREATE TABLE events(id)")
    installed = tmp_path / parent / "GifAgentUI"
    monkeypatch.setattr(launcher.sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(launcher.sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    launcher._setup_runtime_files(str(installed))
    assert (installed / "data/library.db").is_file() is expected


def test_racing_first_run_cannot_clobber_another_installer(libraries, monkeypatch):
    import os
    from app.services import library_seed

    src, dst = libraries
    with closing(sqlite3.connect(src)) as db:
        db.execute("CREATE TABLE events(id)")
    method = "rename" if os.name == "nt" else "link"
    publish = getattr(os, method)

    def concurrent_install(staging, target):
        dst.write_bytes(b"other snapshot")
        return publish(staging, target)

    monkeypatch.setattr(os, method, concurrent_install)
    assert not library_seed.seed_library(src, dst)
    assert dst.read_bytes() == b"other snapshot"
    assert not list(dst.parent.glob(".seed-*"))


def test_existing_installation_is_never_replaced(libraries):
    src, dst = libraries
    src.write_bytes(b"not even a database")
    dst.write_bytes(b"existing data")
    seed(src, dst)
    assert dst.read_bytes() == b"existing data"


def test_invalid_source_leaves_no_partial_database(libraries):
    src, dst = libraries
    src.write_bytes(b"broken sqlite database")
    with pytest.raises(sqlite3.DatabaseError):
        seed(src, dst)
    assert not dst.exists()
    assert not list(dst.parent.glob(".seed-*"))


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_orphaned_sidecars_require_recovery(libraries, suffix):
    src, dst = libraries
    with closing(sqlite3.connect(src)) as db:
        db.execute("CREATE TABLE test(x)")
    sidecar = dst.with_name(dst.name + suffix)
    sidecar.write_bytes(b"pending recovery")
    with pytest.raises(RuntimeError, match="library.db"):
        seed(src, dst)
    assert not dst.exists()
    assert sidecar.read_bytes() == b"pending recovery"
