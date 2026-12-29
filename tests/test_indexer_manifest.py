"""Test FAISS manifest, atomic writes, and verify_index."""
import json
import multiprocessing
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest


def _local_index(tmp_path, monkeypatch, directory_name="faiss"):
    from app import db
    from app.services import indexer

    directory = tmp_path / directory_name
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "library.db"))
    monkeypatch.setattr(indexer, "FAISS_DIR", str(directory))
    for key in ("INDEX_FILE", "MANIFEST_FILE", "ID_MAP_FILE"):
        monkeypatch.setattr(indexer, key, str(directory / Path(getattr(indexer, key)).name))
    monkeypatch.setattr(indexer, "EMBED_MODEL", "test-embedding-4")
    # Always read the test files afresh. Leave the application's singleton untouched.
    monkeypatch.setattr(indexer, "get_index", indexer.MediaIndex)
    return indexer


@pytest.fixture(autouse=True)
def isolated_index(tmp_path, monkeypatch):
    from app import db

    indexer = _local_index(tmp_path, monkeypatch)
    db.init_db()
    return indexer


def test_manifest_created_after_add(isolated_index, tmp_path):
    """A persisted FAISS vector, manifest, ID map and SQL row must agree on reload."""
    indexer = isolated_index
    media_id = "media_TEST_ONLY_MANIFEST"
    vector = [3.0, 4.0, 0.0, 0.0]
    with closing(indexer.get_connection()) as conn, conn:
        conn.execute(
            """INSERT INTO media (media_id, file_path, media_type, created_at, indexed_at)
               VALUES (?, ?, 'gif', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (media_id, str(tmp_path / "sample.gif")),
        )

    idx = indexer.MediaIndex()
    assert idx.count == 0
    vector_id = idx.add(vector, media_id, "media_global")
    manifest = tmp_path / "faiss" / "manifest.json"
    assert manifest.is_file()

    m = json.loads(manifest.read_text(encoding="utf-8"))
    assert m["schema_version"] == 1
    assert "embedding_model" in m
    assert m["embedding_model"] == indexer.EMBED_MODEL
    assert m["dim"] == len(vector) > 0
    assert m["vector_count"] == idx.count == 1
    assert m["index_name"] == "media_index"
    assert m["metric"] == "cosine"
    assert json.loads(Path(indexer.ID_MAP_FILE).read_text(encoding="utf-8")) == {"0": media_id}

    with closing(indexer.get_connection()) as conn:
        row = conn.execute(
            """SELECT vector_id, owner_id, vector_type, index_name, embedding_model, embedding_dim
               FROM vector_refs"""
        ).fetchall()
    assert [tuple(r) for r in row] == [
        (vector_id, media_id, "media_global", m["index_name"], m["embedding_model"], m["dim"])
    ]

    reloaded = indexer.MediaIndex()
    assert reloaded.dim == m["dim"]
    assert reloaded.count == m["vector_count"]
    hit, = reloaded.search(vector, top_k=1)
    assert hit["media_id"] == media_id
    assert hit["score"] == pytest.approx(1.0)
    result = indexer.verify_index()
    assert result["ok"] and result["errors"] == []
    assert result["faiss_ntotal"] == result["id_map_size"] == result["sql_vector_refs"] == 1


def test_verify_detects_mismatch(isolated_index):
    """verify_index should report errors when counts diverge."""
    with closing(isolated_index.get_connection()) as conn, conn:
        conn.execute(
            """INSERT INTO vector_refs (vector_id, owner_type, owner_id, vector_type, index_name, created_at)
               VALUES ('v1', 'media', 'orphan', 'media_global', 'media_index', CURRENT_TIMESTAMP)"""
        )
    result = isolated_index.verify_index()
    assert "faiss_ntotal" in result
    assert "sql_vector_refs" in result
    assert "errors" in result
    assert result["faiss_ntotal"] == 0 and result["sql_vector_refs"] == 1
    assert not result["ok"] and result["errors"]


def test_empty_index_verify_ok(isolated_index):
    """Empty index should verify without error."""
    result = isolated_index.verify_index()
    assert isinstance(result, dict)
    assert result["ok"] and result["errors"] == []
    assert result["faiss_ntotal"] == result["id_map_size"] == result["sql_vector_refs"] == 0


_A = [1.0, 0.0, 0.0, 0.0]
_B = [0.0, 1.0, 0.0, 0.0]


def _seed_media(indexer):
    with closing(indexer.get_connection()) as conn, conn:
        conn.executemany(
            """INSERT INTO media (media_id, file_path, media_type, created_at, indexed_at)
               VALUES (?, ?, 'gif', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            [("a", "a.gif"), ("b", "b.gif")],
        )


def _assert_pair(indexer, reader):
    assert reader.count == 2
    for media_id, query in (("a", _A), ("b", _B)):
        hit, = reader.search(query, top_k=1)
        assert hit["media_id"] == media_id
        assert hit["score"] == pytest.approx(1.0)
    assert indexer.verify_index()["ok"]


@pytest.mark.parametrize("scale", [1e25, 1e-25, 1e-40])
def test_extreme_vectors_retain_their_direction(isolated_index, scale):
    _seed_media(isolated_index)
    index = isolated_index.MediaIndex()
    index.add([scale, scale, 0.0, 0.0], "a")
    index.add(_B, "b")
    hit, = isolated_index.MediaIndex().search([scale, scale, 0.0, 0.0], top_k=1)
    assert hit["media_id"] == "a"
    assert hit["score"] == pytest.approx(1.0)


@pytest.mark.parametrize("invalid", [0, True, "1", 1e40, float("nan"), float("inf")])
def test_undefined_cosine_cannot_publish_or_query(isolated_index, invalid):
    _seed_media(isolated_index)
    index = isolated_index.MediaIndex()
    index.add(_A, "a")
    with pytest.raises(ValueError):
        index.add([0, invalid, 0, 0], "b")
    with pytest.raises(ValueError):
        index.search([0, invalid, 0, 0])
    assert index.count == 1
    assert isolated_index.verify_index()["ok"]


def test_stale_writers_and_reader_refresh_together(isolated_index):
    indexer = isolated_index
    _seed_media(indexer)
    first, second = indexer.MediaIndex(), indexer.MediaIndex()
    first.add(_A, "a")
    second.add(_B, "b")
    _assert_pair(indexer, first)
    _assert_pair(indexer, indexer.MediaIndex())


def test_retry_cannot_borrow_another_vector_type_from_the_same_owner(isolated_index):
    indexer = isolated_index
    _seed_media(indexer)
    writer = indexer.MediaIndex()
    first = writer.add(_A, "a")
    assert writer.add(_A, "a") == first
    second = writer.add(_B, "a", "second")
    files = {path: path.read_bytes() for path in indexer._files()}
    reader = indexer.MediaIndex()
    # v1 stores only the owner per position, so neither possible assignment is proven.
    for query in (_B, _A):
        with pytest.raises(indexer.IndexConsistencyError, match="vector type"):
            reader.add(query, "a", "media_global")
        assert reader.search(query, top_k=1)[0]["score"] == pytest.approx(1.0)
    assert {path: path.read_bytes() for path in indexer._files()} == files
    with closing(indexer.get_connection()) as conn:
        assert dict(conn.execute("SELECT vector_type, vector_id FROM vector_refs")) == {
            "media_global": first, "second": second,
        }
    assert indexer.verify_index()["ok"]


def test_retry_is_proven_when_every_vector_for_the_owner_matches(isolated_index):
    _seed_media(isolated_index)
    writer = isolated_index.MediaIndex()
    first = writer.add(_A, "a")
    second = writer.add(_A, "a", "second")
    assert first != second
    assert writer.add(_A, "a") == first
    assert writer.add(_A, "a", "second") == second
    assert writer.count == 2


def _writer_process(tmp_path, barrier, media_id, vector):
    with pytest.MonkeyPatch.context() as patch:
        indexer = _local_index(tmp_path, patch)
        writer = indexer.MediaIndex()
        barrier.wait(timeout=30)
        writer.add(vector, media_id)


def test_concurrent_processes_publish_consistent_results(tmp_path, isolated_index):
    indexer = isolated_index
    _seed_media(indexer)
    reader = indexer.MediaIndex()
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(3)
    writers = [
        ctx.Process(target=_writer_process, args=(tmp_path, barrier, media_id, vector))
        for media_id, vector in (("a", _A), ("b", _B))
    ]
    for writer in writers:
        writer.start()
    try:
        barrier.wait(timeout=30)
        for writer in writers:
            writer.join(timeout=40)
            assert writer.exitcode == 0
    finally:
        for writer in writers:
            if writer.is_alive():
                writer.terminate()
                writer.join(timeout=5)
    _assert_pair(indexer, reader)


def test_sql_commit_failure_leaves_previous_files_unchanged(isolated_index):
    indexer = isolated_index
    _seed_media(indexer)
    idx = indexer.MediaIndex()
    idx.add(_A, "a")
    original = {path: path.read_bytes() for path in indexer._files()}
    with closing(indexer.get_connection()) as conn, conn:
        # A deferred foreign key fails at COMMIT, after all files have been staged.
        conn.executescript("""
            CREATE TABLE invalid_ref (id TEXT REFERENCES media(media_id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER fail_commit AFTER INSERT ON vector_refs
            BEGIN INSERT INTO invalid_ref VALUES ('missing'); END;
        """)
    with pytest.raises(sqlite3.IntegrityError):
        idx.add(_B, "b")
    assert all(path.read_bytes() == data for path, data in original.items())
    reopened = indexer.MediaIndex()
    assert reopened.count == idx.count == 1
    assert [row["media_id"] for row in reopened.search(_B)] == ["a"]
    with closing(indexer.get_connection()) as conn, conn:
        conn.execute("DROP TRIGGER fail_commit")
    reopened.add(_B, "b")
    _assert_pair(indexer, idx)


@pytest.mark.parametrize("destination", ["INDEX_FILE", "ID_MAP_FILE", "MANIFEST_FILE"])
def test_interrupted_install_recovers_on_restart(isolated_index, monkeypatch, destination):
    indexer = isolated_index
    _seed_media(indexer)
    idx = indexer.MediaIndex()
    idx.add(_A, "a")
    replace = os.replace

    def blocked(src, dst):
        if Path(dst) == Path(getattr(indexer, destination)):
            raise PermissionError("file held open")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(indexer.os, "replace", blocked)
        with pytest.raises(indexer.IndexConsistencyError, match="pending recovery"):
            idx.add(_B, "b")
        with pytest.raises(indexer.IndexConsistencyError, match="recovery failed"):
            idx.search(_A)
    reopened = indexer.MediaIndex()
    _assert_pair(indexer, reopened)
    assert reopened.add(_B, "b") == idx.add(_B, "b")
    _assert_pair(indexer, idx)
    assert not indexer._journal().exists()


def _crash_after_first_replace(tmp_path):
    assert multiprocessing.parent_process() is not None
    with pytest.MonkeyPatch.context() as patch:
        indexer = _local_index(tmp_path, patch)
        replace = os.replace

        def replace_and_exit(src, dst):
            replace(src, dst)
            if Path(dst) == Path(indexer.INDEX_FILE):
                os._exit(47)  # Simulate losing the writer without any finally blocks.

        patch.setattr(indexer.os, "replace", replace_and_exit)
        indexer.MediaIndex().add(_B, "b")


def test_crash_recovery_requires_original_database(tmp_path, isolated_index, monkeypatch):
    from app import db

    indexer = isolated_index
    _seed_media(indexer)
    reader = indexer.MediaIndex()
    reader.add(_A, "a")
    writer = multiprocessing.get_context("spawn").Process(target=_crash_after_first_replace, args=(tmp_path,))
    writer.start()
    try:
        writer.join(timeout=40)
        assert writer.exitcode == 47
    finally:
        if writer.is_alive():
            writer.terminate()
            writer.join(timeout=5)
    journal = indexer._journal().read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(db, "DB_PATH", str(tmp_path / "different.db"))
        db.init_db()
        with pytest.raises(indexer.IndexConsistencyError, match="another library"):
            indexer.MediaIndex()
        assert indexer._journal().read_bytes() == journal
    _assert_pair(indexer, reader)
    _assert_pair(indexer, indexer.MediaIndex())


def test_unchanged_reader_keeps_snapshot_and_checks_returned_refs(isolated_index, monkeypatch):
    indexer = isolated_index
    _seed_media(indexer)
    reader = indexer.MediaIndex()
    reader.add(_A, "a")
    monkeypatch.setattr(indexer, "_sha256", lambda _: pytest.fail("re-hashed unchanged files"))
    assert reader.search(_A)[0]["media_id"] == "a"
    with closing(indexer.get_connection()) as conn, conn:
        conn.execute("UPDATE vector_refs SET owner_id='b' WHERE owner_id='a'")
    with pytest.raises(indexer.IndexConsistencyError, match="Missing SQLite"):
        reader.search(_A)


def test_staging_failure_keeps_memory_and_disk_consistent(isolated_index, monkeypatch):
    indexer = isolated_index
    _seed_media(indexer)
    idx = indexer.MediaIndex()
    idx.add(_A, "a")

    def no_space(*args):
        raise OSError("out of space")

    with monkeypatch.context() as patch:
        patch.setattr(indexer.faiss, "write_index", no_space)
        with pytest.raises(OSError, match="out of space"):
            idx.add(_B, "b")
    assert idx.count == indexer.MediaIndex().count == 1
    assert indexer.verify_index()["ok"]
    idx.add(_B, "b")
    _assert_pair(indexer, idx)


@pytest.mark.parametrize("fault", ["missing-index", "swapped-ids", "wrong-dim", "wrong-count", "wrong-sql"])
def test_corrupt_files_or_refs_fail_closed_without_auto_reset(isolated_index, fault):
    indexer = isolated_index
    _seed_media(indexer)
    idx = indexer.MediaIndex()
    idx.add(_A, "a")
    idx.add(_B, "b")
    if fault == "missing-index":
        index = Path(indexer.INDEX_FILE)
        index.rename(index.with_suffix(".saved"))
    elif fault == "swapped-ids":
        Path(indexer.ID_MAP_FILE).write_text('{"0": "b", "1": "a"}', encoding="utf-8")
    elif fault == "wrong-sql":
        with closing(indexer.get_connection()) as conn, conn:
            conn.execute("UPDATE vector_refs SET owner_id='a' WHERE owner_id='b'")
    else:
        path = Path(indexer.MANIFEST_FILE)
        data = json.loads(path.read_bytes())
        data["dim" if fault == "wrong-dim" else "vector_count"] += 1
        path.write_text(json.dumps(data), encoding="utf-8")
    preserved = {path: path.read_bytes() for path in indexer._files() if path.exists()}
    assert not indexer.verify_index()["ok"]
    with pytest.raises(indexer.IndexConsistencyError):
        indexer.MediaIndex()
    with pytest.raises(indexer.IndexConsistencyError):
        indexer.index_all_annotated()
    assert {p: p.read_bytes() for p in indexer._files() if p.exists()} == preserved


@pytest.mark.parametrize("with_manifest", [True, False])
def test_legacy_index_can_be_verified_and_extended(isolated_index, with_manifest):
    indexer = isolated_index
    _seed_media(indexer)
    indexer.MediaIndex().add(_A, "a")
    path = Path(indexer.MANIFEST_FILE)
    if with_manifest:
        legacy = json.loads(path.read_bytes())
        del legacy["index_sha256"], legacy["id_map_sha256"]
        path.write_text(json.dumps(legacy), encoding="utf-8")
    else:
        path.rename(path.with_suffix(".legacy"))
    with closing(indexer.get_connection()) as conn, conn:
        conn.execute("UPDATE vector_refs SET embedding_model=NULL, embedding_dim=NULL")
    assert indexer.verify_index()["ok"]
    indexer.MediaIndex().add(_B, "b")
    _assert_pair(indexer, indexer.MediaIndex())


def test_unicode_directory_recovers_interrupted_legacy_upgrade(tmp_path, isolated_index, monkeypatch):
    _seed_media(isolated_index)
    isolated_index.MediaIndex().add(_A, "a")
    # Simulate moving a manifest-less library to a directory with a Unicode name.
    old_index, old_map, _ = isolated_index._files()
    indexer = _local_index(tmp_path, monkeypatch, "测试索引")
    root = Path(indexer.FAISS_DIR)
    root.mkdir()
    for old in (old_index, old_map):
        (root / old.name).write_bytes(old.read_bytes())
    reader = indexer.MediaIndex()
    assert reader.search(_A)[0]["score"] == pytest.approx(1.0)
    replace = os.replace

    def interrupt(src, dst):
        if Path(dst) == Path(indexer.ID_MAP_FILE):
            raise PermissionError("held open")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(indexer.os, "replace", interrupt)
        with pytest.raises(indexer.IndexConsistencyError, match="pending recovery"):
            reader.add(_B, "b")
    _assert_pair(indexer, indexer.MediaIndex())
    _assert_pair(indexer, reader)
    assert not indexer._journal().exists()
    assert not list(root.glob("*.pending"))


def test_faiss_reads_the_checked_file_even_with_a_codepage_alias(tmp_path, isolated_index, monkeypatch):
    _seed_media(isolated_index)
    isolated_index.MediaIndex().add(_A, "a")
    files = isolated_index._files()
    # The UTF-8 bytes of é become 茅 under Windows code page 936. Both directories
    # contain valid indices with the same shape but opposite search results.
    name = "é"
    alias = tmp_path / name.encode("utf-8").decode("cp936")
    alias.mkdir()
    decoy = isolated_index.faiss.IndexFlatIP(4)
    decoy.add(np.array([_B], dtype=np.float32))
    wrong_bytes = isolated_index.faiss.serialize_index(decoy).tobytes()
    (alias / files[0].name).write_bytes(wrong_bytes)
    root = tmp_path / name
    root.mkdir()
    for path in files:
        (root / path.name).write_bytes(path.read_bytes())
    indexer = _local_index(tmp_path, monkeypatch, name)
    assert indexer.verify_index()["ok"]
    reader = indexer.MediaIndex()
    assert reader.search(_A)[0]["score"] == pytest.approx(1.0)
    assert reader.search(_B)[0]["score"] == pytest.approx(0.0)
    reader.add(_B, "b")
    _assert_pair(indexer, indexer.MediaIndex())
    assert {p.name: p.read_bytes() for p in alias.iterdir()} == {files[0].name: wrong_bytes}
