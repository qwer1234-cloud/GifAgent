"""Regression checks for preference readers shared with search and indexing."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from app.services import preference_events, preference_memory, preference_types, scoring_events


def test_existing_imports_still_export_the_same_objects() -> None:
    assert preference_memory.REQUIRED_EMBEDDING_MODEL is preference_types.REQUIRED_EMBEDDING_MODEL
    assert preference_memory.REQUIRED_EMBEDDING_DIM is preference_types.REQUIRED_EMBEDDING_DIM
    assert (preference_types.REQUIRED_EMBEDDING_MODEL, preference_types.REQUIRED_EMBEDDING_DIM) == (
        "nomic-embed-text:latest", 768,
    )
    assert preference_events.SCORING_RATINGS is scoring_events.SCORING_RATINGS
    assert preference_events._EFFECTIVE_EVENT_SQL is scoring_events._EFFECTIVE_EVENT_SQL
    assert preference_events.load_latest_scoring_events is scoring_events.load_latest_scoring_events
    assert preference_memory.load_latest_scoring_events is scoring_events.load_latest_scoring_events


def test_favorite_service_and_events_share_the_same_record_helpers() -> None:
    from app.services import favorite_records, favorites

    assert favorites.FavoriteConflict is favorite_records.FavoriteConflict
    assert favorites._favorite_id is favorite_records._favorite_id
    assert favorites._path_key is favorite_records._path_key
    assert favorites._shared_correction_id is favorite_records._shared_correction_id
    assert favorites.claim_favorite is favorite_records.claim_favorite
    assert favorites.claim_corrected_favorite is favorite_records.claim_corrected_favorite
    assert favorites.remove_linked_favorite is favorite_records.remove_linked_favorite
    assert preference_events.claim_corrected_favorite is favorite_records.claim_corrected_favorite
    assert preference_events.remove_linked_favorite is favorite_records.remove_linked_favorite


def test_readers_do_not_pull_in_feedback_writes_or_the_profile_builder() -> None:
    # The pytest process may have imported writers during collection.
    probe = """
import sys
from app.services import collections, library_search, review_vectors, vector_health
assert 'app.services.preference_memory' not in sys.modules
from app.services import preference_memory, preference_profile_snapshot
for name in ('favorites', 'preference_events', 'learning_jobs', 'candidate_vectors', 'embedding'):
    assert 'app.services.' + name not in sys.modules, name
from app.services import favorite_records
assert 'app.services.preference_events' not in sys.modules
from app.services import preference_events
assert 'app.services.favorites' not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=30,
    )


def test_latest_is_chosen_before_filtering_and_query_never_writes() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """CREATE TABLE preference_events (
                 event_id TEXT PRIMARY KEY, target_type TEXT, target_id TEXT, rating TEXT,
                 created_at TEXT, supersedes_event_id TEXT, undone_at TEXT,
                 source_video_sha256 TEXT DEFAULT 's', scenario_keys_json TEXT DEFAULT '[]',
                 event_kind TEXT DEFAULT 'feedback')"""
        )
        conn.executemany(
            """INSERT INTO preference_events
               (event_id, target_type, target_id, rating, created_at, supersedes_event_id, undone_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [
                ("b", "candidate_gif", "x", "dislike", "01", None, None),
                ("a", "candidate_gif", "x", "like", "01", None, None),
                ("c", "media", "x", "favorite", "02", None, None),
                ("d", "candidate_gif", "x", "like", "03", None, "04"),
                ("e", "candidate_gif", "y", "like", "04", None, None),
                ("f", "candidate_gif", "y", "skip", "05", None, None),
                ("g", "candidate_gif", "z", "like", "06", None, None),
                ("h", "candidate_gif", "z", "dislike", "07", "g", "08"),
                ("i", "candidate_gif", "w", "like", "09", None, None),
            ],
        )
        conn.execute("PRAGMA query_only=ON")
        result = scoring_events.load_latest_scoring_events(conn)
        assert [(key, row["event_id"]) for key, row in result.items()] == [
            ("candidate_gif:x", "b"), ("media:x", "c"), ("candidate_gif:w", "i"),
        ]
        assert conn.in_transaction
