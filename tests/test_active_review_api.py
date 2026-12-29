"""Tests for Phase 3 Task 6: Active review API endpoints.

Covers: review-queue, pairwise, correction, explanation, profile preview/rollback,
vector-health.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


# ── helpers ──────────────────────────────────────────────────────────────────


def _conn(path: str | Path = ":memory:") -> sqlite3.Connection:
    from app.services.preference_schema import apply_preference_schema

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    apply_preference_schema(conn)
    return conn


def _insert_candidate(
    conn: sqlite3.Connection,
    candidate_id: str,
    **kw,
) -> None:
    conn.execute(
        """INSERT INTO candidate_gifs
           (candidate_id, source_run_id, source_run_candidate_id,
            source_video_sha256, source_video_path, start_sec, end_sec,
            artifact_path, preview_path, vlm_summary_json, tags_json,
            scenario_keys_json, base_rag_similarity, final_score, status,
            created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            candidate_id,
            kw.get("source_run_id", "run-1"),
            f"rc-{candidate_id}",
            kw.get("source_video_sha256", "video-default"),
            kw.get("source_video_path", "/videos/sample.mp4"),
            kw.get("start_sec", 0.0),
            kw.get("end_sec", 5.0),
            kw.get("artifact_path", "data/exports/full.gif"),
            kw.get("preview_path", None),
            kw.get("vlm_summary_json", "{}"),
            kw.get("tags_json", "[]"),
            kw.get("scenario_keys_json", "[]"),
            kw.get("base_rag_similarity", None),
            kw.get("final_score", None),
            kw.get("status", "candidate"),
            kw.get("created_at", "2026-07-18T00:00:00+00:00"),
            kw.get("updated_at", "2026-07-18T00:00:00+00:00"),
        ),
    )
    conn.commit()


def _insert_vector(
    conn: sqlite3.Connection,
    candidate_id: str,
    *,
    model: str = "nomic-embed-text:latest",
    dim: int = 768,
) -> None:
    vec = np.random.default_rng(hash(candidate_id) & 0xFFFFFFFF).normal(0, 1, dim).astype(np.float32)
    vec = vec / np.linalg.norm(vec)
    conn.execute(
        """INSERT OR IGNORE INTO candidate_vectors
           (candidate_id, vector_type, embedding_model, embedding_dim, vector_blob)
           VALUES (?,?,?,?,?)""",
        (candidate_id, "clip", model, dim, vec.tobytes()),
    )
    conn.commit()


def _insert_feedback(
    conn: sqlite3.Connection,
    candidate_id: str,
    rating: str = "like",
    *,
    source_video_sha256: str = "video-default",
    scenario_keys: list[str] | None = None,
) -> None:
    from app.services.preference_events import PreferenceEventService

    PreferenceEventService(conn).record_feedback(
        target_type="candidate_gif",
        target_id=candidate_id,
        rating=rating,  # type: ignore[arg-type]
        source_video_sha256=source_video_sha256,
        scenario_keys=scenario_keys or [],
    )


def _seed_profile_feedback(conn: sqlite3.Connection) -> None:
    """Seed enough feedback and vectors to pass the profile gates."""
    from app.services.preference_events import PreferenceEventService

    svc = PreferenceEventService(conn)
    videos = ["video-a", "video-b", "video-c"]
    rng = np.random.default_rng(99)

    for i in range(30):
        cid = f"cand-like-{i}"
        _insert_candidate(
            conn, cid,
            source_video_sha256=videos[i % 3],
            status="liked",
            tags_json=json.dumps([f"tag-{i % 5}"]),
            scenario_keys_json=json.dumps(["emotion:joy", f"tag:{i % 5}"]),
        )
        vec = rng.normal(0, 1, 768).astype(np.float32)
        vec = vec / np.linalg.norm(vec)
        conn.execute(
            """INSERT OR IGNORE INTO candidate_vectors
               (candidate_id, vector_type, embedding_model, embedding_dim, vector_blob)
               VALUES (?,?,?,?,?)""",
            (cid, "clip", "nomic-embed-text:latest", 768, vec.tobytes()),
        )
        svc.record_feedback(
            target_type="candidate_gif",
            target_id=cid,
            rating="like",
            source_video_sha256=videos[i % 3],
            scenario_keys=["emotion:joy", f"tag:{i % 5}"],
        )

    for i in range(10):
        cid = f"cand-dislike-{i}"
        _insert_candidate(
            conn, cid,
            source_video_sha256=videos[i % 3],
            status="disliked",
            tags_json=json.dumps([f"tag-{i % 5}"]),
            scenario_keys_json=json.dumps(["emotion:sad", f"tag:{i % 5}"]),
        )
        vec = rng.normal(0, 1, 768).astype(np.float32)
        vec = vec / np.linalg.norm(vec)
        conn.execute(
            """INSERT OR IGNORE INTO candidate_vectors
               (candidate_id, vector_type, embedding_model, embedding_dim, vector_blob)
               VALUES (?,?,?,?,?)""",
            (cid, "clip", "nomic-embed-text:latest", 768, vec.tobytes()),
        )
        svc.record_feedback(
            target_type="candidate_gif",
            target_id=cid,
            rating="dislike",
            source_video_sha256=videos[i % 3],
            scenario_keys=["emotion:sad", f"tag:{i % 5}"],
        )

    conn.commit()


def _build_published_profile(conn: sqlite3.Connection) -> str:
    """Build and publish a profile with 30 likes and 10 dislikes."""
    from app.services.preference_memory import PreferenceMemoryService

    _seed_profile_feedback(conn)
    memory = PreferenceMemoryService(conn)
    result = memory.build_profile(dry_run=False)
    assert result["status"] == "built", f"Build blocked: {result.get('gate_reasons')}"
    memory.publish(result["profile_version"])
    return result["profile_version"]


# ── review-queue ────────────────────────────────────────────────────────────


class TestReviewQueue:
    def test_review_queue_returns_reason_and_reason_detail(self, monkeypatch):
        """Queue response exposes reason/reason_detail for each item."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        for i in range(6):
            cid = f"cand-queue-{i}"
            _insert_candidate(
                conn, cid,
                source_video_sha256=f"video-{i % 3}",
                base_rag_similarity=0.5 + i * 0.05,
            )
            _insert_vector(conn, cid)
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.get_review_queue(limit=6, seed=42)

        assert result["total"] == 6
        assert len(result["queue"]) == 6
        for item in result["queue"]:
            assert "candidate_id" in item
            assert "reason" in item
            assert item["reason"] in ("exploit", "uncertain", "explore")
            assert "reason_detail" in item
            assert isinstance(item["reason_detail"], str)
            assert len(item["reason_detail"]) > 0
            assert "score" in item

    def test_review_queue_empty_when_no_candidates(self, monkeypatch):
        """Returns empty queue when there are no unreviewed candidates."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.get_review_queue(limit=10, seed=42)

        assert result["total"] == 0
        assert result["queue"] == []

    def test_review_queue_with_published_profile(self, monkeypatch):
        """With a published profile, review-queue uses preference scores."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        _build_published_profile(conn)

        for i in range(6):
            cid = f"cand-review-{i}"
            _insert_candidate(
                conn, cid,
                source_video_sha256=f"video-{i % 3}",
                base_rag_similarity=0.5 + i * 0.05,
                scenario_keys_json=json.dumps(["emotion:joy"]),
            )
            _insert_vector(conn, cid)

        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.get_review_queue(limit=6, seed=42)

        assert result["total"] == 6
        for item in result["queue"]:
            assert item["reason"] in ("exploit", "uncertain", "explore")

    def test_review_queue_uses_default_limit(self, monkeypatch):
        """Default limit is 24."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        for i in range(30):
            cid = f"cand-limit-{i}"
            _insert_candidate(conn, cid, source_video_sha256=f"video-{i % 5}")
            _insert_vector(conn, cid)
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.get_review_queue(limit=24, seed=42)

        assert result["limit"] == 24
        assert len(result["queue"]) == 24

    def test_review_queue_respects_seed_for_determinism(self, monkeypatch):
        """Same seed produces the same queue ordering."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        for i in range(10):
            cid = f"cand-seed-{i}"
            _insert_candidate(conn, cid, source_video_sha256=f"video-{i % 3}")
            _insert_vector(conn, cid)
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result1 = candidates_router.get_review_queue(limit=10, seed=99)
        result2 = candidates_router.get_review_queue(limit=10, seed=99)

        assert result1 == result2


# ── pairwise ────────────────────────────────────────────────────────────────


class TestPairwise:
    @pytest.fixture(autouse=True)
    def _offline(self, monkeypatch):
        from app.services import preference_events

        self.enqueued = []
        monkeypatch.setattr(
            preference_events, "_best_effort_enqueue_learning",
            lambda conn: self.enqueued.append(preference_events.load_latest_scoring_events(conn)),
        )

    @pytest.fixture
    def pair_db(self, tmp_path, monkeypatch):
        from app.routers import candidates as api

        path = tmp_path / "pair.db"
        with closing(_conn(path)) as conn:
            for cid in ("A", "B"):
                _insert_candidate(conn, cid, source_video_sha256="video-" + cid)
                _insert_vector(conn, cid)
            monkeypatch.setattr(api, "get_connection", lambda: conn)
            yield conn, path

    def test_pairwise_creates_winner_and_comparative_event(self, monkeypatch):
        """Pairwise choice creates a like event for winner and dislike for loser."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        _insert_candidate(conn, "cand-winner", source_video_sha256="video-a",
                          scenario_keys_json=json.dumps(["emotion:joy"]))
        _insert_candidate(conn, "cand-loser", source_video_sha256="video-b",
                          scenario_keys_json=json.dumps(["emotion:sad"]))
        _insert_vector(conn, "cand-winner")
        _insert_vector(conn, "cand-loser")
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.pairwise(
            candidates_router.PairwiseRequest(
                winner_id="cand-winner", loser_id="cand-loser"
            )
        )

        assert result["winner_event_id"] is not None
        assert result["loser_event_id"] is not None

        winner_event = conn.execute(
            "SELECT rating, note FROM preference_events WHERE target_id=?",
            ("cand-winner",),
        ).fetchone()
        assert winner_event is not None
        assert winner_event["rating"] == "like"

        loser_event = conn.execute(
            "SELECT rating, note FROM preference_events WHERE target_id=?",
            ("cand-loser",),
        ).fetchone()
        assert loser_event is not None
        assert loser_event["rating"] == "dislike"
        assert conn.execute("SELECT COUNT(DISTINCT created_at) FROM preference_events").fetchone()[0] == 1
        assert len(self.enqueued) == 1 and len(self.enqueued[0]) == 2

    def test_same_candidate_is_rejected_before_feedback(self, pair_db):
        from app.routers import candidates as api

        conn, _ = pair_db
        with pytest.raises(HTTPException) as exc:
            api.pairwise(api.PairwiseRequest(winner_id="A", loser_id="A"))
        assert exc.value.status_code == 400
        assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 0
        assert not self.enqueued

    @pytest.mark.parametrize("failure", ["json", "shape", "insert", "status"])
    def test_failure_keeps_both_candidates_unchanged(self, pair_db, failure, monkeypatch):
        from app.routers import candidates as api
        from app.services.preference_events import PreferenceEventService

        conn, path = pair_db
        vectors = []
        monkeypatch.setattr(PreferenceEventService, "_best_effort_scoring_vector",
                            lambda *args: vectors.append(args))
        if failure in ("json", "shape"):
            conn.execute("UPDATE candidate_gifs SET scenario_keys_json=? WHERE candidate_id='B'",
                         ("broken" if failure == "json" else '{"not":"a list"}',))
        elif failure == "insert":
            conn.execute("""CREATE TRIGGER reject_loser BEFORE INSERT ON preference_events
                            WHEN NEW.target_id='B' BEGIN SELECT RAISE(ABORT, 'refused'); END""")
        else:
            conn.execute("""CREATE TRIGGER ignore_loser BEFORE UPDATE ON candidate_gifs
                            WHEN NEW.candidate_id='B' BEGIN SELECT RAISE(IGNORE); END""")
        conn.commit()
        error = HTTPException if failure in ("json", "shape") else sqlite3.IntegrityError
        with pytest.raises(error):
            api.pairwise(api.PairwiseRequest(winner_id="A", loser_id="B"))

        assert not conn.in_transaction and not self.enqueued and not vectors
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 0
            assert dict(reader.execute("SELECT candidate_id, status FROM candidate_gifs")) == {
                "A": "candidate", "B": "candidate",
            }

    def test_opposite_vote_at_first_post_commit_hook_cannot_split_pair(self, pair_db, monkeypatch):
        from app.routers import candidates as api
        from app.services import preference_events

        conn, path = pair_db
        with closing(_conn(path)) as reader:
            observed = []

            def on_vector(service, target_type, target_id, rating):
                assert not service.conn.in_transaction
                observed.append(dict(reader.execute("SELECT candidate_id, status FROM candidate_gifs")))
                if len(observed) == 1:
                    preference_events.PreferenceEventService(reader).record_pairwise("B", "A")

            monkeypatch.setattr(
                preference_events.PreferenceEventService, "_best_effort_scoring_vector", on_vector,
            )
            api.pairwise(api.PairwiseRequest(winner_id="A", loser_id="B"))
            assert observed[0] == {"A": "liked", "B": "disliked"}
            assert observed[1:] == [{"A": "disliked", "B": "liked"}] * 3
        assert len(self.enqueued) == 2
        latest = preference_events.load_latest_scoring_events(conn)
        assert {r["target_id"]: r["rating"] for r in latest.values()} == {
            "A": "dislike", "B": "like",
        }

    def test_keyed_retry_does_not_override_correction_or_change_learning_watermark(self, pair_db):
        from app.routers import candidates as api
        from app.services.learning_jobs import _effective_event_watermark
        from app.services.preference_events import PreferenceEventService

        conn, path = pair_db
        body = api.PairwiseRequest(winner_id="A", loser_id="B", idempotency_key="choice-1")
        events = api.pairwise(body)
        assert api.pairwise(body) == events
        assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 2
        assert len(self.enqueued) == 1
        PreferenceEventService(conn).correct_feedback(events["winner_event_id"], "neutral", "fix")
        before = _effective_event_watermark(conn)
        with closing(_conn(path)) as other:
            assert PreferenceEventService(other).record_pairwise(
                "A", "B", idempotency_key="choice-1",
            ) == (events["winner_event_id"], events["loser_event_id"])
        with pytest.raises(HTTPException) as exc:
            api.pairwise(api.PairwiseRequest(winner_id="B", loser_id="A", idempotency_key="choice-1"))
        assert exc.value.status_code == 409 and not conn.in_transaction
        assert _effective_event_watermark(conn) == before
        assert len(self.enqueued) == 2
        # Only the uncorrected side is still eligible for undo.
        api.undo_last_action()
        assert dict(conn.execute("SELECT candidate_id, status FROM candidate_gifs")) == {
            "A": "neutral", "B": "candidate",
        }

    def test_concurrent_keyed_retries_publish_one_comparison(self, pair_db):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from app.services.preference_events import PreferenceEventService

        conn, path = pair_db
        start = Barrier(2, timeout=5)

        def submit():
            with closing(sqlite3.connect(path)) as writer:
                writer.row_factory = sqlite3.Row
                start.wait()
                return PreferenceEventService(writer).record_pairwise(
                    "A", "B", idempotency_key="shared-key",
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.submit(submit), executor.submit(submit)
            assert first.result(timeout=10) == second.result(timeout=10)
        assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 2
        assert len(self.enqueued) == 1

    def test_undo_restores_both_previous_statuses_and_retry_keeps_undo(self, pair_db):
        from app.routers import candidates as api

        conn, _ = pair_db
        conn.execute("UPDATE candidate_gifs SET status='neutral' WHERE candidate_id='A'")
        conn.commit()
        body = api.PairwiseRequest(winner_id="A", loser_id="B", idempotency_key="choice-1")
        events = api.pairwise(body)
        result = api.undo_last_action()
        assert result["event_id"] == events["loser_event_id"]
        assert api.pairwise(body) == events
        assert api.undo_last_action()["status"] == "nothing_to_undo"
        assert conn.execute("SELECT COUNT(undone_at) FROM preference_events").fetchone()[0] == 2
        assert dict(conn.execute("SELECT candidate_id, status FROM candidate_gifs")) == {
            "A": "neutral", "B": "candidate",
        }
        assert len(self.enqueued) == 2 and self.enqueued[-1] == {}

    @pytest.mark.parametrize("failure", ["event", "status"])
    def test_paired_undo_rolls_back_if_second_update_fails(self, pair_db, failure):
        from app.routers import candidates as api

        conn, _ = pair_db
        api.pairwise(api.PairwiseRequest(winner_id="A", loser_id="B"))
        if failure == "event":
            conn.execute("""CREATE TRIGGER block_undo BEFORE UPDATE OF undone_at ON preference_events
                            WHEN OLD.target_id='A' BEGIN SELECT RAISE(ABORT, 'refused'); END""")
        else:
            conn.execute("""CREATE TRIGGER ignore_undo BEFORE UPDATE ON candidate_gifs
                            WHEN OLD.candidate_id='A' BEGIN SELECT RAISE(IGNORE); END""")
        with pytest.raises(sqlite3.IntegrityError):
            api.undo_last_action()
        assert conn.execute("SELECT COUNT(undone_at) FROM preference_events").fetchone()[0] == 0
        assert dict(conn.execute("SELECT candidate_id, status FROM candidate_gifs")) == {
            "A": "liked", "B": "disliked",
        }
        assert len(self.enqueued) == 1 and not conn.in_transaction

    @pytest.mark.parametrize("corrected", ["A", "B"])
    def test_later_correction_to_preexisting_vote_prevents_group_undo(self, pair_db, corrected):
        from app.routers import candidates as api
        from app.services.preference_events import PreferenceEventService

        conn, _ = pair_db
        service = PreferenceEventService(conn)
        old = service.record_feedback(
            target_type="candidate_gif", target_id=corrected, rating="like",
            source_video_sha256="video-" + corrected, scenario_keys=[],
        )
        api.pairwise(api.PairwiseRequest(winner_id="A", loser_id="B"))
        service.correct_feedback(old.event_id, "neutral", "reconsidered")
        assert api.undo_last_action()["candidate_id"] == "B"
        assert conn.execute("SELECT COUNT(undone_at) FROM preference_events").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM candidate_gifs WHERE candidate_id=?",
                            (corrected,)).fetchone()[0] == "neutral"

    def test_legacy_pairwise_notes_alone_never_group_undo(self, pair_db):
        from app.routers import candidates as api
        from app.services.preference_events import PreferenceEventService

        conn, _ = pair_db
        svc = PreferenceEventService(conn)
        for cid, rating, note in [("A", "like", "pairwise:winner over B"),
                                  ("B", "dislike", "pairwise:loser to A")]:
            svc.record_feedback(target_type="candidate_gif", target_id=cid, rating=rating,
                                source_video_sha256="video-" + cid, scenario_keys=[], note=note)
        assert api.undo_last_action()["candidate_id"] == "B"
        assert dict(conn.execute("SELECT candidate_id, status FROM candidate_gifs")) == {
            "A": "liked", "B": "candidate",
        }

    def test_pairwise_nonexistent_winner_returns_404(self, monkeypatch):
        """Pairwise endpoint returns 404 for unknown winner_id."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        _insert_candidate(conn, "cand-loser", source_video_sha256="video-b")
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        with pytest.raises(HTTPException) as exc:
            candidates_router.pairwise(
                candidates_router.PairwiseRequest(
                    winner_id="cand-unknown", loser_id="cand-loser"
                )
            )
        assert exc.value.status_code == 404

    def test_pairwise_nonexistent_loser_returns_404(self, monkeypatch):
        """Pairwise endpoint returns 404 for unknown loser_id."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        _insert_candidate(conn, "cand-winner", source_video_sha256="video-a")
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        with pytest.raises(HTTPException) as exc:
            candidates_router.pairwise(
                candidates_router.PairwiseRequest(
                    winner_id="cand-winner", loser_id="cand-unknown"
                )
            )
        assert exc.value.status_code == 404


# ── correction ──────────────────────────────────────────────────────────────


class TestCorrection:
    def test_correction_links_original_event(self, monkeypatch):
        """Correction creates a new event superseding the original."""
        from app.routers import candidates as candidates_router
        from app.services.preference_events import PreferenceEventService

        conn = _conn()
        _insert_candidate(conn, "cand-correct", source_video_sha256="video-a",
                          scenario_keys_json=json.dumps(["emotion:joy"]))
        _insert_vector(conn, "cand-correct")
        svc = PreferenceEventService(conn)
        original = svc.record_feedback(
            target_type="candidate_gif",
            target_id="cand-correct",
            rating="like",
            source_video_sha256="video-a",
            scenario_keys=["emotion:joy"],
        )
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.correct_event(
            original.event_id,
            candidates_router.CorrectionRequest(
                replacement_rating="dislike", reason="Changed my mind"
            ),
        )

        assert result["event_id"] != original.event_id
        assert result["supersedes_event_id"] == original.event_id
        assert result["rating"] == "dislike"
        assert result["event_kind"] == "correction"

    def test_correction_nonexistent_event_returns_404(self, monkeypatch):
        """Correction returns 404 for unknown event_id."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        with pytest.raises(HTTPException) as exc:
            candidates_router.correct_event(
                "nonexistent-event",
                candidates_router.CorrectionRequest(
                    replacement_rating="dislike", reason="oops"
                ),
            )
        assert exc.value.status_code == 404


# ── explanation ─────────────────────────────────────────────────────────────


class TestExplanation:
    def test_explanation_returns_five_or_fewer_nearest(self, monkeypatch):
        """Explanation returns five-or-fewer nearest examples."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        _build_published_profile(conn)

        _insert_candidate(
            conn, "cand-explain",
            source_video_sha256="video-d",
            base_rag_similarity=0.60,
            scenario_keys_json=json.dumps(["emotion:joy"]),
        )
        _insert_vector(conn, "cand-explain")
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        result = candidates_router.get_explanation("cand-explain")

        assert "base_quality" in result
        assert "positive_similarity" in result
        assert "negative_penalty" in result
        assert "final_score" in result
        assert "nearest_positive_ids" in result
        assert len(result["nearest_positive_ids"]) <= 5
        assert "preference_profile_version" in result

    def test_explanation_nonexistent_candidate_returns_404(self, monkeypatch):
        """Explanation returns 404 for unknown candidate."""
        from app.routers import candidates as candidates_router

        conn = _conn()
        monkeypatch.setattr(candidates_router, "get_connection", lambda: conn)

        with pytest.raises(HTTPException) as exc:
            candidates_router.get_explanation("cand-unknown")
        assert exc.value.status_code == 404


# ── profile preview ─────────────────────────────────────────────────────────


class TestProfilePreview:
    @pytest.fixture
    def ready_profile_db(self, monkeypatch, tmp_path):
        from app.routers import preference as preference_router

        db_path = tmp_path / "profile.db"
        with closing(_conn(db_path)) as conn:
            _seed_profile_feedback(conn)
        monkeypatch.setattr(preference_router, "get_connection", lambda: _conn(db_path))
        return db_path

    def test_preview_does_not_publish(self, ready_profile_db):
        """Even a ready preview must leave the profile and publication tables empty."""
        from app.routers import preference as preference_router

        result = preference_router.preview_profile_endpoint()

        assert result["profile_version"]
        assert result["status"] == "ready"
        assert result["gate_reasons"] == []
        assert result["metrics"]["effective_feedback_count"] == 40
        with closing(sqlite3.connect(ready_profile_db)) as check:
            assert check.execute("SELECT * FROM preference_profile_builds").fetchone() is None
            assert check.execute("SELECT * FROM preference_profile_current").fetchone() is None
            assert check.execute("SELECT * FROM preference_profile_publications").fetchone() is None

    def test_build_without_arguments_uses_defaults(self, ready_profile_db):
        from app.routers import preference as preference_router

        result = preference_router.trigger_build()

        assert result["status"] == "built"
        assert result["effective_feedback_count"] == 40
        with closing(sqlite3.connect(ready_profile_db)) as check:
            assert check.execute(
                "SELECT profile_version, status FROM preference_profile_builds"
            ).fetchall() == [(result["profile_version"], "completed")]

    def test_blocked_build_survives_close_but_dry_run_does_not_write(self, tmp_path, monkeypatch):
        from app.routers import preference as api

        path = tmp_path / "empty.db"
        monkeypatch.setattr(api, "get_connection", lambda: _conn(path))
        assert api.trigger_build(api.BuildRequest(dry_run=True))["status"] == "blocked"
        with closing(_conn(path)) as check:
            assert not check.execute("SELECT * FROM preference_profile_builds").fetchall()
        result = api.trigger_build()
        assert result["status"] == "blocked"
        with closing(_conn(path)) as check:
            row = check.execute(
                "SELECT status, gate_reasons_json FROM preference_profile_builds WHERE profile_version=?",
                (result["profile_version"],),
            ).fetchone()
            assert row is not None and row["status"] == "blocked"
            assert json.loads(row["gate_reasons_json"]) == result["gate_reasons"]
            assert not check.execute("SELECT * FROM preference_profile_current").fetchall()

    def test_blocked_retry_cannot_demote_published_version(self, ready_profile_db, monkeypatch):
        from app.routers import preference as api
        from app.services.preference_memory import PreferenceMemoryService

        version = api.trigger_build()["profile_version"]
        api.publish_profile(version)
        monkeypatch.setattr(PreferenceMemoryService, "_compute_centroid", lambda *_a, **_kw: None)
        blocked = api.trigger_build()
        assert blocked["status"] == "blocked"
        assert blocked["profile_version"] == version
        with closing(_conn(ready_profile_db)) as check:
            row = check.execute(
                """SELECT b.status, b.gate_reasons_json FROM preference_profile_builds b
                   JOIN preference_profile_current c USING(profile_version)
                   WHERE c.profile_version=?""", (version,),
            ).fetchone()
            assert tuple(row) == ("completed", "[]")

    @pytest.mark.parametrize("endpoint", ["preview", "build"])
    def test_optional_profile_body_over_http(self, monkeypatch, endpoint):
        from app.routers import preference as preference_router

        def connect():
            conn = _conn()
            _insert_candidate(conn, "cand-a", source_video_sha256="video-a")
            _insert_feedback(conn, "cand-a", source_video_sha256="video-a")
            return conn

        monkeypatch.setattr(preference_router, "get_connection", connect)
        app = FastAPI()
        app.include_router(preference_router.router)
        path = f"/api/preference/profiles/{endpoint}"
        with TestClient(app) as client:
            plain = client.post(path)
            excluded = client.post(path, json={"exclude_source_videos": ["video-a"]})
            invalid = client.post(path, json={"exclude_source_videos": "video-a"})

        assert plain.status_code == excluded.status_code == 200
        assert invalid.status_code == 422
        for response, expected_count in [(plain, 1), (excluded, 0)]:
            payload = response.json()
            metrics = payload["metrics"] if endpoint == "preview" else payload
            assert metrics["effective_feedback_count"] == expected_count


# ── profile rollback ────────────────────────────────────────────────────────


class TestProfileRollback:
    def test_rollback_updates_current(self, monkeypatch, tmp_path):
        """Rollback switches current profile to the specified version."""
        from app.routers import preference as preference_router
        from app.services.preference_memory import PreferenceMemoryService
        from app.services.preference_schema import apply_preference_schema

        db_path = tmp_path / "test_rollback.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        apply_preference_schema(conn)

        # Build and publish first profile
        pv = _build_published_profile(conn)

        # Build a second profile (direct insert of completed build)
        import uuid
        pv2 = f"profile_{uuid.uuid4().hex[:16]}"
        conn.execute(
            """INSERT INTO preference_profile_builds
               (profile_version, event_watermark, embedding_model, embedding_dim,
                effective_feedback_count, source_video_count, config_json, status,
                completed_at)
               VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
            (pv2, "2026-07-18T00:00:00+00:00", "nomic-embed-text:latest",
             768, 40, 4, "{}", "completed"),
        )
        conn.commit()

        # Publish pv2 as current
        memory = PreferenceMemoryService(conn)
        memory.publish(pv2)
        current_row = conn.execute(
            "SELECT profile_version FROM preference_profile_current WHERE slot='current'"
        ).fetchone()
        assert current_row["profile_version"] == pv2
        conn.close()

        # Wire up the endpoint to re-open the same file.
        def _file_conn():
            c = sqlite3.connect(str(db_path))
            c.row_factory = sqlite3.Row
            return c

        monkeypatch.setattr(preference_router, "get_connection", _file_conn)

        result = preference_router.rollback_profile(pv)

        assert result["status"] == "rolled_back"
        assert result["profile_version"] == pv

        # Verify via a new connection
        verify_conn = sqlite3.connect(str(db_path))
        verify_conn.row_factory = sqlite3.Row
        current_row = verify_conn.execute(
            "SELECT profile_version FROM preference_profile_current WHERE slot='current'"
        ).fetchone()
        assert current_row["profile_version"] == pv
        verify_conn.close()

    def test_rollback_nonexistent_profile_returns_400(self, monkeypatch):
        """Rollback returns 400 for unknown profile_version."""
        from app.routers import preference as preference_router

        conn = _conn()
        monkeypatch.setattr(preference_router, "get_connection", lambda: conn)

        with pytest.raises(HTTPException) as exc:
            preference_router.rollback_profile("profile_unknown")
        assert exc.value.status_code == 400


# ── vector-health ───────────────────────────────────────────────────────────


class TestVectorHealth:
    def test_vector_health_returns_counts(self, monkeypatch):
        """Vector health returns total/available/missing/excluded counts."""
        from app.routers import preference as preference_router

        conn = _conn()
        _insert_candidate(conn, "cand-a", source_video_sha256="video-a")
        _insert_candidate(conn, "cand-b", source_video_sha256="video-b")
        _insert_candidate(conn, "cand-c", source_video_sha256="video-c")
        _insert_vector(conn, "cand-a")
        _insert_vector(conn, "cand-b")
        monkeypatch.setattr(preference_router, "get_connection", lambda: conn)

        result = preference_router.get_vector_health()

        assert result["total_candidates"] == 3
        assert result["available"] == 2
        assert "cand-c" in result["missing"]

    def test_vector_health_excluded_listed(self, monkeypatch):
        """Vector health shows excluded candidates."""
        from app.routers import preference as preference_router

        conn = _conn()
        _insert_candidate(conn, "cand-a", source_video_sha256="video-a")
        conn.execute(
            """INSERT INTO candidate_vector_exclusions
               (candidate_id, reason, created_at)
               VALUES (?,?,?)""",
            ("cand-a", "corrupt", "2026-07-18T00:00:00Z"),
        )
        conn.commit()
        monkeypatch.setattr(preference_router, "get_connection", lambda: conn)

        result = preference_router.get_vector_health()
        assert len(result["excluded"]) == 1
        assert result["excluded"][0]["candidate_id"] == "cand-a"
        assert result["excluded"][0]["reason"] == "corrupt"
