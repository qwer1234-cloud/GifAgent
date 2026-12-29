"""Read-only preview and atomic, repeatable local preference builds."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import numpy as np
import pytest

from app.services.preference_memory import PreferenceMemoryService, preview_profile
from app.services.preference_profile_snapshot import build_source_isolated_profile_snapshot
from app.services.preference_types import ProfileBuildConfig
from app.services.review_vectors import current_review_profile
from tests.test_preference_profiles import profile_db, seeded_db, seeded_db_with_vectors


def _rows(conn):
    return {
        table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in ("preference_profiles", "preference_profile_builds", "preference_profile_current")
    }


def _snapshot(conn, config):
    return build_source_isolated_profile_snapshot(conn, excluded_source_videos=set(), config=config)


@pytest.mark.parametrize("k", [1, 3])
def test_sql_parameter_limits_do_not_change_profile_or_manifest(seeded_db_with_vectors, k):
    db = seeded_db_with_vectors
    config = ProfileBuildConfig(multi_centroid_k=k)
    with closing(sqlite3.connect(":memory:")) as low:
        low.row_factory = sqlite3.Row
        db.backup(low)
        low.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
        low.execute("PRAGMA reverse_unordered_selects=ON")
        assert preview_profile(low, config) == preview_profile(db, config)
        actual = _snapshot(low, config)
        assert actual == _snapshot(db, config)
        assert len(actual.manifest["vectors"]) == 40


def test_simultaneous_builds_keep_one_copy_of_each_scope(seeded_db_with_vectors, tmp_path):
    path = tmp_path / "profile.db"
    with closing(sqlite3.connect(path)) as writer:
        seeded_db_with_vectors.backup(writer)
        writer.execute("PRAGMA journal_mode=WAL")
    ready = threading.Barrier(4, timeout=10)

    def build(_):
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            ready.wait()
            result = PreferenceMemoryService(db).build_profile()
            return result, db.total_changes

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(build, range(4)))
    assert all(r == results[0][0] and r["status"] == "built" for r, _ in results)
    assert sum(bool(changes) for _, changes in results) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM preference_profiles WHERE scope='global'").fetchone() == (1,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_successful_profile_build_does_not_commit_caller_work(seeded_db_with_vectors):
    db = seeded_db_with_vectors
    before = _rows(db)
    db.execute("UPDATE candidate_gifs SET final_score=0.42")
    assert PreferenceMemoryService(db).build_profile()["status"] == "built"
    assert db.in_transaction
    db.rollback()
    assert _rows(db) == before


def test_explicit_prefixed_tag_takes_precedence_over_generated_alias(seeded_db_with_vectors):
    import json

    db = seeded_db_with_vectors
    db.execute("""UPDATE candidate_gifs SET tags_json = CASE
                  WHEN status='liked' THEN '["x","a"]' ELSE '["tag:x","tag:a"]' END""")
    db.commit()
    assert PreferenceMemoryService(db).build_profile()["status"] == "built"
    tags = json.loads(db.execute(
        "SELECT tag_weights_json FROM preference_profiles WHERE scope='global'"
    ).fetchone()[0])
    for key in ("x", "a"):
        assert tags[key] > 0 and tags["tag:" + key] < 0


def test_metadata_insert_failure_prevents_any_profile_scope(seeded_db_with_vectors):
    db = seeded_db_with_vectors
    db.execute("""CREATE TRIGGER no_build BEFORE INSERT ON preference_profile_builds
                  BEGIN SELECT RAISE(IGNORE); END""")
    before = _rows(db)
    with pytest.raises(sqlite3.IntegrityError):
        PreferenceMemoryService(db).build_profile()
    assert _rows(db) == before
    assert not db.in_transaction


@pytest.mark.parametrize("bad", [b"x", b"\0" * (768 * 4), np.full(768, np.nan, dtype=np.float32).tobytes(),
                                 np.ones(384, dtype=np.float32).tobytes(), "mistyped"],
                         ids=["short", "zero", "nan", "wrong-dim", "non-blob"])
def test_unusable_clip_blocks_preview_and_build_without_losing_previous_profile(seeded_db_with_vectors, bad):
    db = seeded_db_with_vectors
    memory = PreferenceMemoryService(db)
    built = memory.build_profile()
    memory.publish(built["profile_version"])
    original = _rows(db)
    db.execute("UPDATE candidate_vectors SET vector_blob=? WHERE candidate_id='cand-like-0'", (bad,))
    db.commit()
    preview = preview_profile(db, ProfileBuildConfig())
    assert preview.status == "blocked"
    assert preview.metrics["candidate_vector_count"] == 39
    assert _rows(db) == original
    for dry in [True, False]:
        reply = memory.build_profile(dry_run=dry)
        assert reply["status"] == "blocked" and tuple(reply["gate_reasons"]) == preview.gate_reasons
    assert _rows(db) == original


def test_duplicate_build_keeps_rows_publication_and_active_ranking(seeded_db_with_vectors):
    db = seeded_db_with_vectors
    service = PreferenceMemoryService(db)
    first = service.build_profile()
    service.publish(first["profile_version"])
    rows = _rows(db)
    changes = db.total_changes
    assert service.build_profile() == first
    assert _rows(db) == rows and db.total_changes == changes
    assert current_review_profile(db).version == first["profile_version"]


@pytest.mark.parametrize("global_only", [True, False])
def test_preexisting_scopes_on_blocked_build_are_not_replaced(seeded_db_with_vectors, global_only):
    db = seeded_db_with_vectors
    service = PreferenceMemoryService(db)
    version = service.build_profile()["profile_version"]
    service.publish(version)
    # An old build could overwrite the build status without removing its rows.
    db.execute("UPDATE preference_profile_builds SET status='blocked'")
    if global_only:
        db.execute("DELETE FROM preference_profiles WHERE scope='scenario'")
        db.execute("UPDATE candidate_vectors SET vector_blob=? WHERE candidate_id='cand-like-0'",
                   (np.ones(768, dtype=np.float32).tobytes(),))
    db.commit()
    original, changes = _rows(db), db.total_changes
    preview = preview_profile(db, ProfileBuildConfig())
    assert preview.status == "blocked"
    assert any("profile_version_conflict" in reason for reason in preview.gate_reasons)
    for dry in (True, False):
        reply = service.build_profile(dry_run=dry)
        assert reply["status"] == "blocked" and tuple(reply["gate_reasons"]) == preview.gate_reasons
    assert _rows(db) == original and changes == db.total_changes
    assert current_review_profile(db).version is None


def test_blocked_build_without_old_scopes_can_be_repaired(seeded_db_with_vectors):
    db = seeded_db_with_vectors
    service = PreferenceMemoryService(db)
    row = db.execute("SELECT * FROM candidate_vectors WHERE candidate_id='cand-like-0'").fetchone()
    db.execute("DELETE FROM candidate_vectors WHERE candidate_id='cand-like-0'")
    db.commit()
    blocked = service.build_profile()
    assert blocked["status"] == "blocked"
    db.execute(f"INSERT INTO candidate_vectors VALUES ({','.join('?' for _ in row)})", tuple(row))
    db.commit()
    assert preview_profile(db, ProfileBuildConfig()).status == "ready"
    result = service.build_profile()
    assert result["profile_version"] == blocked["profile_version"] and result["status"] == "built"


def test_older_identical_global_rows_are_usable_but_conflicts_fail_closed(seeded_db_with_vectors):
    db = seeded_db_with_vectors
    service = PreferenceMemoryService(db)
    first = service.build_profile()
    service.publish(first["profile_version"])
    db.execute("""INSERT INTO preference_profiles SELECT 'old',profile_version,scope,scenario_key,
                  like_count,dislike_count,neutral_count,confidence,liked_centroid_blob,disliked_centroid_blob,
                  tag_weights_json,created_at FROM preference_profiles WHERE scope='global'""")
    db.commit()
    rows = _rows(db)
    assert current_review_profile(db).version == first["profile_version"]
    assert service.build_profile() == first
    assert _rows(db) == rows
    db.execute("UPDATE preference_profiles SET confidence=0.123 WHERE profile_id='old'")
    db.commit()
    assert current_review_profile(db).version is None
    assert service.build_profile()["status"] == "blocked"


@pytest.mark.parametrize("drift", ["vector", "tag", "scenario"])
def test_existing_version_cannot_be_overwritten_by_input_drift(seeded_db_with_vectors, drift):
    db = seeded_db_with_vectors
    service = PreferenceMemoryService(db)
    service.publish(service.build_profile()["profile_version"])
    original = _rows(db)
    if drift == "vector":
        db.execute("UPDATE candidate_vectors SET vector_blob=? WHERE candidate_id='cand-like-0'",
                   (np.ones(768, dtype=np.float32).tobytes(),))
    elif drift == "tag":
        db.execute("""UPDATE candidate_gifs SET tags_json='["new-tag"]' WHERE candidate_id='cand-like-0'""")
    else:
        db.execute("""UPDATE preference_events SET scenario_keys_json='["new"]'""")
    db.commit()
    preview = preview_profile(db, ProfileBuildConfig())
    assert preview.status == "blocked"
    assert any("conflict" in reason for reason in preview.gate_reasons)
    for dry in [True, False]:
        result = service.build_profile(dry_run=dry)
        assert result["status"] == "blocked"
        assert result["profile_version"] == preview.profile_version
        assert tuple(result["gate_reasons"]) == preview.gate_reasons
        assert _rows(db) == original


@pytest.mark.parametrize("outer", [True, False])
@pytest.mark.parametrize("failure", ["ABORT", "IGNORE"])
def test_interrupted_profile_write_does_not_leave_completed_metadata(seeded_db_with_vectors, outer, failure):
    db = seeded_db_with_vectors
    action = "RAISE(IGNORE)" if failure == "IGNORE" else "RAISE(ABORT,'injected')"
    db.execute(f"""CREATE TRIGGER suppress_scenario BEFORE INSERT ON preference_profiles
                   WHEN NEW.scope='scenario' BEGIN SELECT {action}; END""")
    if outer:
        db.execute("UPDATE candidate_gifs SET final_score=0.42")
    before = _rows(db)
    with pytest.raises(sqlite3.IntegrityError):
        PreferenceMemoryService(db).build_profile()
    assert _rows(db) == before
    assert db.in_transaction == outer
    if outer:
        assert db.execute("SELECT final_score FROM candidate_gifs LIMIT 1").fetchone()[0] == 0.42
        db.rollback()
    db.execute("DROP TRIGGER suppress_scenario")
    assert PreferenceMemoryService(db).build_profile()["status"] == "built"
    assert not db.in_transaction
