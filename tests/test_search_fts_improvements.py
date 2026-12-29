import json
import logging
import sqlite3

import numpy as np
import pytest

from app.db import init_db
from app.routers.candidates import _materialize_filesystem_candidates_for_folder
from app.services.candidates import CandidateService
from app.services.collections import CollectionService
from app.services.library_search import LibrarySearchService, SearchQuery
from app.services.preference_schema import apply_preference_schema
from app.services.workbench_schema import (
    SearchResultItem,
    apply_collections_schema,
    apply_search_schema,
)


@pytest.fixture
def test_db(tmp_path):
    db_path = tmp_path / "test_library.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS candidate_gifs (
            candidate_id TEXT PRIMARY KEY,
            source_run_id TEXT,
            source_run_candidate_id TEXT,
            source_video_sha256 TEXT,
            source_video_path TEXT,
            start_sec REAL,
            end_sec REAL,
            artifact_path TEXT,
            preview_path TEXT,
            vlm_summary_json TEXT,
            tags_json TEXT,
            scenario_keys_json TEXT,
            base_rag_similarity REAL,
            final_score REAL,
            status TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS candidate_vectors (
            candidate_id TEXT,
            vector_type TEXT,
            embedding_model TEXT,
            embedding_dim INTEGER,
            vector_blob BLOB,
            PRIMARY KEY(candidate_id, vector_type, embedding_model, embedding_dim)
        );
        """
    )
    apply_search_schema(conn)
    apply_collections_schema(conn)
    apply_preference_schema(conn)
    conn.commit()
    yield conn, db_path
    conn.close()


def _seed_fts_candidates(conn, start=1, stop=6):
    conn.executemany(
        """INSERT INTO candidate_gifs (candidate_id, vlm_summary_json, tags_json, created_at,
                                      source_video_path, start_sec, end_sec, status)
           VALUES (?, ?, '[]', '2026-08-01', 'fixture.mp4', 0, 1, 'candidate')""",
        [(f"c{i}", json.dumps({"caption": f"original {i}"})) for i in range(start, stop)],
    )
    conn.commit()


def _fts_rows(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT candidate_id, summary FROM candidate_search_fts ORDER BY candidate_id"
    )]


def test_startup_logs_failed_fts_repair_and_retries_after_fix(test_db, monkeypatch, caplog):
    conn, path = test_db
    monkeypatch.setattr("app.db.DB_PATH", str(path))
    _seed_fts_candidates(conn)
    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":["bad"]}'
                    WHERE candidate_id='c3'""")
    conn.commit()
    caplog.set_level(logging.INFO, logger="app.db")

    init_db()
    assert "Auto FTS rebuild failed in init_db" in caplog.text
    assert "Auto-healed empty FTS" not in caplog.text
    assert _fts_rows(conn) == []

    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":"fixed"}'
                    WHERE candidate_id='c3'""")
    conn.commit()
    caplog.clear()
    init_db()
    assert "Auto-healed empty FTS index: 5 candidates indexed" in caplog.text
    assert _fts_rows(conn) == [(f"c{i}", "fixed" if i == 3 else f"original {i}") for i in range(1, 6)]


@pytest.mark.parametrize("previous", [False, True])
def test_failed_force_preserves_search_and_retries_on_plain_rebuild(test_db, previous):
    conn, path = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    if previous:
        assert svc.rebuild_index().inserted == 5
    published = _fts_rows(conn)
    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":"changed"}'""")
    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":["bad"]}'
                    WHERE candidate_id='c3'""")
    conn.commit()

    failed = svc.rebuild_index(batch_size=2, force=True)
    assert failed.errors == 1 and "c3" in failed.error_details[0]
    assert failed.inserted == failed.batch_commits == 0
    assert _fts_rows(conn) == published

    # A fresh connection must not depend on an in-memory retry flag.
    retry = sqlite3.connect(path)
    retry.row_factory = sqlite3.Row
    try:
        retry.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":"fixed"}'
                         WHERE candidate_id='c3'""")
        retry.commit()
        restarted = LibrarySearchService(retry)
        report = restarted.rebuild_index(batch_size=2)
        assert report.errors == 0 and report.inserted == report.scanned == 5
        assert _fts_rows(retry) == [(f"c{i}", "fixed" if i == 3 else "changed") for i in range(1, 6)]
        assert restarted.rebuild_index().scanned == 0
    finally:
        retry.close()


def test_failed_incremental_batch_never_skips_bad_row_or_loses_existing_fts(test_db):
    conn, _ = test_db
    _seed_fts_candidates(conn, stop=3)
    svc = LibrarySearchService(conn)
    assert svc.rebuild_index().inserted == 2
    _seed_fts_candidates(conn, start=3)
    # A materializer may have written the FTS row independently of the cursor.
    conn.execute("INSERT INTO candidate_search_fts (candidate_id, summary) VALUES ('c4', 'old')")
    conn.execute("UPDATE candidate_gifs SET tags_json='42' WHERE candidate_id='c4'")
    conn.commit()
    published = _fts_rows(conn)
    failed = svc.rebuild_index(batch_size=1)
    assert failed.errors == 1 and "c4" in failed.error_details[0]
    assert _fts_rows(conn) == published
    assert failed.last_candidate_id == "c2"
    assert conn.execute("SELECT last_candidate_id FROM search_index_state").fetchone()[0] == "c2"

    conn.execute("UPDATE candidate_gifs SET tags_json='[]' WHERE candidate_id='c4'")
    conn.commit()
    report = svc.rebuild_index(batch_size=1)
    assert report.scanned == report.inserted == 3
    assert _fts_rows(conn) == [(f"c{i}", f"original {i}") for i in range(1, 6)]
    assert tuple(conn.execute(
        "SELECT last_candidate_id, indexed_count, total_count FROM search_index_state"
    ).fetchone()) == ("c5", 5, 5)
    assert svc.rebuild_index().scanned == 0


@pytest.mark.parametrize("orphan", [False, True])
def test_plain_rebuild_heals_legacy_hole_before_watermark(test_db, orphan):
    conn, _ = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    svc.rebuild_index()
    conn.execute("DELETE FROM candidate_search_fts WHERE candidate_id='c3'")
    conn.execute("UPDATE search_index_state SET indexed_count=4 WHERE last_candidate_id='c5'")
    if orphan:
        conn.execute("INSERT INTO candidate_search_fts (candidate_id) VALUES ('orphan')")
    conn.commit()

    report = svc.rebuild_index()
    assert report.errors == 0 and report.inserted == 5
    assert _fts_rows(conn) == [(f"c{i}", f"original {i}") for i in range(1, 6)]
    assert svc.rebuild_index().scanned == 0


@pytest.mark.parametrize("extras", [("c3",), ("orphan",), ("c3", "orphan")])
def test_complete_cursor_repairs_phantom_hits_and_orphans(test_db, extras, monkeypatch):
    monkeypatch.delenv("GIFAGENT_SEARCH_FTS_V2", raising=False)
    conn, _ = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    assert svc.rebuild_index().inserted == 5
    conn.executemany(
        "INSERT INTO candidate_search_fts(candidate_id, summary) VALUES (?, 'phantom')",
        [(key,) for key in extras],
    )
    conn.commit()
    match = "SELECT candidate_id FROM candidate_search_fts WHERE candidate_search_fts MATCH 'phantom'"
    assert len(conn.execute(match).fetchall()) == len(extras)
    query = SearchQuery(text="phantom")
    assert svc.search(query).total == (1 if "c3" in extras else 0)

    report = svc.rebuild_index(batch_size=2)
    assert report.errors == 0
    assert svc.search(query).total == 0
    assert not conn.execute(match).fetchall()
    assert _fts_rows(conn) == [(f"c{i}", f"original {i}") for i in range(1, 6)]
    assert svc.rebuild_index().scanned == 0


def test_incremental_rebuild_only_visits_new_already_materialized_ids(test_db):
    conn, _ = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    assert svc.rebuild_index().inserted == 5
    _seed_fts_candidates(conn, start=6, stop=8)
    conn.execute("INSERT INTO candidate_search_fts(candidate_id, summary) VALUES ('c7', 'stale')")
    conn.commit()
    report = svc.rebuild_index(batch_size=1)
    assert report.scanned == report.inserted == 2
    assert _fts_rows(conn) == [(f"c{i}", f"original {i}") for i in range(1, 8)]
    assert svc.rebuild_index().scanned == 0


def test_forced_watermark_exception_retries_old_rows_after_restart(test_db):
    conn, path = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    svc.rebuild_index()
    published = _fts_rows(conn)
    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":"updated"}' WHERE candidate_id='c1'""")
    conn.execute(
        """CREATE TRIGGER reject_cursor BEFORE INSERT ON search_index_state
           BEGIN SELECT RAISE(ABORT, 'cursor refused'); END"""
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="cursor refused"):
        svc.rebuild_index(batch_size=1, force=True)
    assert not conn.in_transaction
    assert _fts_rows(conn) == published

    retry = sqlite3.connect(path)
    retry.row_factory = sqlite3.Row
    try:
        retry.execute("DROP TRIGGER reject_cursor")
        report = LibrarySearchService(retry).rebuild_index()
        assert report.errors == 0 and report.inserted == 5
        assert _fts_rows(retry) == [("c1", "updated"), *published[1:]]
    finally:
        retry.close()


def test_failed_force_retry_marker_obeys_caller_transaction(test_db):
    conn, _ = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    svc.rebuild_index()
    published = _fts_rows(conn)
    conn.execute("BEGIN")
    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":"changed"}'""")
    conn.execute(
        """CREATE TRIGGER reject_cursor BEFORE INSERT ON search_index_state
           BEGIN SELECT RAISE(ABORT, 'cursor refused'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError, match="cursor refused"):
        svc.rebuild_index(force=True)
    assert conn.in_transaction
    assert _fts_rows(conn) == published
    assert conn.execute("SELECT last_candidate_created_at FROM search_index_state").fetchone()[0] is None
    assert conn.execute("SELECT vlm_summary_json FROM candidate_gifs").fetchone()[0] == '{"caption":"changed"}'
    conn.rollback()
    assert svc.rebuild_index().scanned == 0
    assert _fts_rows(conn) == published


def test_watermark_write_failure_rolls_back_even_in_autocommit(test_db):
    conn, _ = test_db
    conn.isolation_level = None
    _seed_fts_candidates(conn, stop=3)
    svc = LibrarySearchService(conn)
    svc.rebuild_index()
    published = _fts_rows(conn)
    _seed_fts_candidates(conn, start=3)
    conn.execute(
        """CREATE TRIGGER reject_cursor BEFORE INSERT ON search_index_state
           BEGIN SELECT RAISE(ABORT, 'cursor refused'); END"""
    )

    with pytest.raises(sqlite3.IntegrityError, match="cursor refused"):
        svc.rebuild_index(batch_size=1)

    assert not conn.in_transaction
    assert _fts_rows(conn) == published
    assert conn.execute("SELECT last_candidate_id FROM search_index_state").fetchone()[0] == "c2"
    conn.execute("DROP TRIGGER reject_cursor")
    assert svc.rebuild_index().inserted == 3


def test_force_rebuild_does_not_publish_intermediate_batches(test_db):
    conn, path = test_db
    _seed_fts_candidates(conn)
    svc = LibrarySearchService(conn)
    svc.rebuild_index()
    published = _fts_rows(conn)
    conn.execute("""UPDATE candidate_gifs SET vlm_summary_json='{"caption":"changed"}'""")
    conn.commit()
    observed = []
    reader = sqlite3.connect(path, timeout=0)

    def observe(statement):
        if statement.startswith("INSERT INTO candidate_search_fts"):
            observed.append(_fts_rows(reader))

    try:
        conn.set_trace_callback(observe)
        assert svc.rebuild_index(batch_size=1, force=True).inserted == 5
        assert observed == [published] * 5
        assert _fts_rows(reader) == [(f"c{i}", "changed") for i in range(1, 6)]
    finally:
        conn.set_trace_callback(None)
        reader.close()


def test_rebuild_index_force_cleans_empty_fts_when_state_stale(test_db):
    conn, _ = test_db
    # Insert 5 candidates
    for i in range(1, 6):
        conn.execute(
            """INSERT INTO candidate_gifs
               (candidate_id, vlm_summary_json, tags_json, created_at, status)
               VALUES (?, ?, ?, ?, ?)""",
            (
                f"cand_{i:03d}",
                json.dumps({"caption": f"woman dancing scene {i}"}),
                json.dumps(["dance", "joy"]),
                f"2026-08-0{i}T00:00:00+00:00",
                "candidate",
            ),
        )
    conn.commit()

    svc = LibrarySearchService(conn)
    # First build
    report1 = svc.rebuild_index()
    assert report1.inserted == 5
    assert conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0] == 5

    # Simulate broken state: FTS table is dropped/cleared, but state table says completed
    conn.execute("DELETE FROM candidate_search_fts")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0] == 0
    state_row = conn.execute("SELECT last_candidate_id FROM search_index_state WHERE id=1").fetchone()
    assert state_row["last_candidate_id"] == "cand_005"

    # Rebuild: should automatically detect FTS is empty and do a full clean re-index
    report2 = svc.rebuild_index()
    assert report2.inserted == 5
    assert conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0] == 5


def test_rebuild_index_explicit_force(test_db):
    conn, _ = test_db
    for i in range(1, 4):
        conn.execute(
            """INSERT INTO candidate_gifs
               (candidate_id, vlm_summary_json, tags_json, created_at, status)
               VALUES (?, ?, ?, ?, ?)""",
            (
                f"cand_{i:03d}",
                json.dumps({"caption": f"scene {i}"}),
                json.dumps(["action"]),
                f"2026-08-0{i}T00:00:00+00:00",
                "candidate",
            ),
        )
    conn.commit()

    svc = LibrarySearchService(conn)
    svc.rebuild_index()
    assert conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0] == 3

    # Force rebuild
    report = svc.rebuild_index(force=True)
    assert report.inserted == 3
    assert conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0] == 3


def test_init_db_auto_heals_empty_fts_with_stale_state(test_db, monkeypatch):
    conn, db_path = test_db
    monkeypatch.setattr("app.db.DB_PATH", str(db_path))

    for i in range(1, 4):
        conn.execute(
            """INSERT INTO candidate_gifs
               (candidate_id, vlm_summary_json, tags_json, created_at, status)
               VALUES (?, ?, ?, ?, ?)""",
            (
                f"cand_{i:03d}",
                json.dumps({"caption": f"scene {i}"}),
                json.dumps(["tag"]),
                f"2026-08-0{i}T00:00:00+00:00",
                "candidate",
            ),
        )
    # Stale search_index_state
    conn.execute(
        """INSERT OR REPLACE INTO search_index_state
           (id, last_candidate_id, last_candidate_created_at, indexed_count, total_count, updated_at)
           VALUES (1, 'cand_003', '2026-08-03T00:00:00+00:00', 3, 3, '2026-08-03T00:00:00')"""
    )
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0] == 0

    # Call init_db
    init_db(apply_preference=True)

    # Verify auto-healing restored FTS index
    new_conn = sqlite3.connect(db_path)
    count = new_conn.execute("SELECT COUNT(*) FROM candidate_search_fts").fetchone()[0]
    assert count == 3
    new_conn.close()


def test_candidate_service_and_import_sync_deduplicates_fts(test_db):
    conn, _ = test_db
    svc = CandidateService(conn, embed_fn=lambda _: [1.0] * 768)

    run_cand = {
        "run_candidate_id": "rcand_1",
        "source_video_sha256": "v123",
        "source_video_path": "/videos/test.mp4",
        "artifact_path": "data/exports/test.gif",
        "preview_path": "data/thumbs/test.jpg",
        "start_sec": 10.0,
        "end_sec": 15.0,
        "vlm_summary": {"caption": "woman dancing in bedroom"},
        "tags": ["dance", "bedroom"],
        "base_rag_similarity": 0.8,
        "final_score": 0.85,
    }

    # Insert candidate
    res1 = svc.materialize_run_candidate("run_1", run_cand)
    cid = res1.candidate_id

    # Verify FTS row created
    rows = conn.execute(
        "SELECT candidate_id, summary, tags FROM candidate_search_fts WHERE candidate_id = ?",
        (cid,),
    ).fetchall()
    assert len(rows) == 1
    assert "dancing" in rows[0]["summary"]

    # Re-insert with updated caption by clearing candidate_gifs but keeping candidate_search_fts
    conn.execute("DELETE FROM candidate_gifs WHERE candidate_id = ?", (cid,))
    conn.commit()
    run_cand["vlm_summary"] = {"caption": "woman dancing in hallway"}
    svc.materialize_run_candidate("run_1", run_cand)

    # Verify strictly 1 row in UNINDEXED FTS5 table (no duplicate accumulation)
    rows_after = conn.execute(
        "SELECT candidate_id, summary, tags FROM candidate_search_fts WHERE candidate_id = ?",
        (cid,),
    ).fetchall()
    assert len(rows_after) == 1
    assert "hallway" in rows_after[0]["summary"]


def test_import_folder_syncs_and_deduplicates_fts(test_db, tmp_path):
    conn, _ = test_db
    folder = tmp_path / "gifs"
    folder.mkdir()
    gif1 = folder / "movie_clip_001.gif"
    gif1.write_bytes(b"GIF89a dummy content")

    # Import folder
    created = _materialize_filesystem_candidates_for_folder(conn, folder)
    assert created == 1

    # Verify FTS row exists
    fts_rows = conn.execute("SELECT candidate_id, source_path FROM candidate_search_fts").fetchall()
    assert len(fts_rows) == 1

    # Re-import should not duplicate in FTS
    created2 = _materialize_filesystem_candidates_for_folder(conn, folder)
    assert created2 == 0
    fts_rows2 = conn.execute("SELECT candidate_id, source_path FROM candidate_search_fts").fetchall()
    assert len(fts_rows2) == 1


def test_collections_farthest_first_diversity_with_no_vectors_in_selected(test_db):
    conn, _ = test_db
    search_svc = LibrarySearchService(conn)
    svc = CollectionService(conn, search_service=search_svc)

    def _make_item(cid: str, score: float) -> SearchResultItem:
        return SearchResultItem(
            candidate_id=cid,
            preview_path=f"data/thumbs/{cid}.jpg",
            source_video_path=f"/videos/{cid}.mp4",
            start_sec=0.0,
            end_sec=5.0,
            duration=5.0,
            summary="sample summary",
            tags=["sample"],
            status="candidate",
            score=score,
            created_at="2026-08-01T00:00:00+00:00",
        )

    items = [
        _make_item("c1", 0.9),
        _make_item("c2", 0.8),
        _make_item("c3", 0.7),
        _make_item("c4", 0.6),
    ]

    # None of the candidates have vectors in candidate_vectors
    # This previously crashed with ValueError: min() arg is an empty sequence
    selected = svc._farthest_first_select(items, target_count=3, diversity_weight=0.5)
    assert len(selected) == 3
    assert [cid for cid, _ in selected] == ["c1", "c2", "c3"]


def test_rank_with_text_logs_warning_and_surfaces_diagnostic(test_db, caplog):
    conn, _ = test_db
    svc = LibrarySearchService(conn)

    # Corrupt or drop the FTS table to simulate operational error
    conn.execute("DROP TABLE candidate_search_fts")
    conn.commit()

    # Insert a candidate so query has targets
    conn.execute(
        """INSERT INTO candidate_gifs
           (candidate_id, created_at, status)
           VALUES ('cand_1', '2026-08-01T00:00:00+00:00', 'candidate')"""
    )
    conn.commit()

    with caplog.at_level(logging.WARNING):
        res = svc.search(SearchQuery(text="bedroom"))
        assert res.degraded is True
        assert "FTS query error" in res.diagnosis
        assert any("FTS query failed" in r.message for r in caplog.records)


def test_index_health_logs_warning_on_missing_or_failed_tables(test_db, caplog):
    conn, _ = test_db
    svc = LibrarySearchService(conn)

    # Drop candidate_search_fts to trigger warning
    conn.execute("DROP TABLE candidate_search_fts")
    conn.commit()

    with caplog.at_level(logging.WARNING):
        health = svc.index_health()
        assert health.indexed_in_fts == 0
        assert any("candidate_search_fts query failed" in r.message for r in caplog.records)


@pytest.fixture
def fts_inputs(tmp_path):
    from scripts.token_sprint.build_fts_v2 import INPUTS_MANIFEST_NAME

    sprint_root = tmp_path / "token_sprint"
    sprint_root.mkdir()
    source = tmp_path / "source.db"
    source.touch()
    (sprint_root / INPUTS_MANIFEST_NAME).write_text(
        json.dumps({"source_db_abs": str(source.resolve())}), encoding="utf-8"
    )
    return sprint_root, source


def test_build_fts_v2_allow_production_guard(tmp_path, fts_inputs):
    from scripts.token_sprint.build_fts_v2 import _guard_db_target, BuildError

    sprint_root, _ = fts_inputs
    dist_db = tmp_path / "dist" / "GifAgentUI" / "data" / "library.db"
    dist_db.parent.mkdir(parents=True, exist_ok=True)
    dist_db.touch()

    # Without allow_production: must raise BuildError
    with pytest.raises(BuildError, match="must not point under a dist/ tree"):
        _guard_db_target(dist_db, sprint_root, allow_production=False)

    # With allow_production: succeeds
    _guard_db_target(dist_db, sprint_root, allow_production=True)


def test_build_fts_v2_also_protects_the_source_outside_dist(fts_inputs):
    from scripts.token_sprint.build_fts_v2 import BuildError, _guard_db_target

    sprint_root, source = fts_inputs
    with pytest.raises(BuildError, match="production library pinned"):
        _guard_db_target(source, sprint_root)
    _guard_db_target(source, sprint_root, allow_production=True)


@pytest.mark.parametrize("allow_production", [False, True])
def test_build_fts_v2_never_writes_the_original_snapshot(fts_inputs, allow_production):
    from scripts.token_sprint.build_fts_v2 import SNAPSHOT_ORIGINAL_NAME, BuildError, _guard_db_target

    sprint_root, _ = fts_inputs
    original = sprint_root / SNAPSHOT_ORIGINAL_NAME
    original.touch()
    with pytest.raises(BuildError, match="read-only snapshot original"):
        _guard_db_target(original, sprint_root, allow_production=allow_production)
