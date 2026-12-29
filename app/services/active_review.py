"""Read a review queue or a ranking explanation using the same published profile rules.

The caller owns the connection. This adapter handles database rows and scoring,
leaving the queue allocation algorithm independent of SQL and HTTP.
"""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from app.services.review_vectors import (
    CLIP_FIELDS, CLIP_JOIN, current_review_profile, review_clip, review_inputs,
)

if TYPE_CHECKING:
    from app.services.ranking_explanations import ScoreBreakdown
    from app.services.review_queue import ReviewQueueItem


class ReviewItemUnavailable(LookupError):
    """A candidate or its compatible clip vector is unavailable."""


def select_review_queue(conn: sqlite3.Connection, *, limit: int, seed: int) -> list[ReviewQueueItem]:
    from app.services.review_queue import (
        ReviewCandidate,
        build_review_queue,
    )

    profile = current_review_profile(conn)
    # Preserve the old status/score index order for ties. The join has a fixed
    # parameter count even when most pending candidates have no vector yet.
    rows = conn.execute(
        f"""SELECT {CLIP_FIELDS}, c.source_video_sha256, c.base_rag_similarity
            FROM candidate_gifs c {CLIP_JOIN}
            WHERE c.status='candidate' AND v.vector_blob IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM favorite_gifs f WHERE f.candidate_id=c.candidate_id)
            ORDER BY c.final_score, c.rowid""",
        (profile.model, profile.dim),
    )

    reranker = None
    if profile.version is not None:
        from app.services.reranker import PreferenceReranker

        reranker = PreferenceReranker(conn)

    # Build ReviewCandidate objects.
    review_candidates: list[ReviewCandidate] = []
    for row in rows:
        cid = row["candidate_id"]
        vec = review_clip(row)
        if vec is None:
            continue

        preference_score = 0.5
        calibrated_probability = 0.5

        if reranker is not None:
            base_sim, scenario_keys = review_inputs(conn, row)
            result = reranker.score(
                candidate_vector=vec,
                base_rag_similarity=base_sim,
                scenario_keys=scenario_keys,
                profile_version=profile.version,
                enabled=True,
            )
            preference_score = result.get("final_score", 0.5)
            # Clamp calibrated_probability away from boundaries.
            calibrated_probability = max(0.01, min(0.99, preference_score))

        review_candidates.append(ReviewCandidate(
            candidate_id=cid,
            source_video_sha256=row["source_video_sha256"],
            preference_score=preference_score,
            calibrated_probability=calibrated_probability,
            vector=vec,
            cluster_key=row["source_video_sha256"],
        ))

    return build_review_queue(review_candidates, limit=limit, seed=seed)


def explain_candidate(conn: sqlite3.Connection, candidate_id: str) -> ScoreBreakdown:
    from app.services.ranking_explanations import compute_ranking_explanation

    profile = current_review_profile(conn)
    row = conn.execute(
        f"""SELECT {CLIP_FIELDS}, c.base_rag_similarity
            FROM candidate_gifs c {CLIP_JOIN} WHERE c.candidate_id=?""",
        (profile.model, profile.dim, candidate_id),
    ).fetchone()
    if row is None:
        raise ReviewItemUnavailable(f"Candidate {candidate_id} not found")

    candidate_vector = review_clip(row)
    if candidate_vector is None:
        raise ReviewItemUnavailable(f"No vector found for candidate {candidate_id}")

    base_sim, scenario_keys = review_inputs(conn, row)

    result = compute_ranking_explanation(
        conn=conn,
        candidate_id=candidate_id,
        candidate_vector=candidate_vector,
        base_rag_similarity=base_sim,
        scenario_keys=scenario_keys,
        profile_version=profile.version,
        enabled=profile.version is not None,
    )
    if profile.version is None:
        result["inactive_reasons"]["profile"] = "no usable published preference profile"
    return result
