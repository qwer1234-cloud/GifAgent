"""Read-only selection of compatible clip vectors for review and explanations."""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from app.services.preference_types import REQUIRED_EMBEDDING_DIM, REQUIRED_EMBEDDING_MODEL
from app.services.vector_math import l2_normalize


@dataclass(frozen=True)
class ReviewProfile:
    model: str = REQUIRED_EMBEDDING_MODEL
    dim: int = REQUIRED_EMBEDDING_DIM
    version: str | None = None


def current_review_profile(conn: sqlite3.Connection) -> ReviewProfile:
    row = conn.execute(
        """SELECT b.embedding_model,b.embedding_dim,b.profile_version
           FROM preference_profile_current p
           JOIN preference_profile_builds b ON b.profile_version=p.profile_version
           WHERE p.slot='current' AND b.status='completed'"""
    ).fetchone()
    if (row is None or not isinstance(row[0], str) or not row[0]
            or not isinstance(row[1], int) or row[1] < 1):
        return ReviewProfile()
    profile = ReviewProfile(*row)
    # A damaged centroid must not promote NaN to a maximum score or take
    # healthy clips out of the queue. Keep their model, disable the scorer.
    fallback = ReviewProfile(profile.model, profile.dim)
    global_count = 0
    for scope, confidence, liked, disliked in conn.execute(
        """SELECT scope, confidence, liked_centroid_blob, disliked_centroid_blob
           FROM (
               SELECT DISTINCT scope, scenario_key, like_count, dislike_count, neutral_count,
                      confidence, liked_centroid_blob, disliked_centroid_blob, tag_weights_json
               FROM preference_profiles WHERE profile_version=?
           )""",
        (profile.version,),
    ):
        global_count += int(scope == "global")
        if not isinstance(confidence, (int, float)) or not math.isfinite(confidence):
            return fallback
        for blob in (liked, disliked):
            if blob is None:
                continue
            # One centroid or a packed sequence of complete prototypes.
            if (not isinstance(blob, bytes) or not blob or len(blob) % (profile.dim * 4)
                    or not np.isfinite(np.frombuffer(blob, dtype=np.float32)).all()):
                return fallback
    return profile if global_count == 1 else fallback


# Match the profile builder's role/model/dimension before reading a BLOB. Keep
# the candidate even when ineligible so explanation can distinguish a missing ID.
CLIP_FIELDS = """c.candidate_id, c.vlm_summary_json, c.tags_json, c.scenario_keys_json,
                 v.vector_blob, v.text_schema_version, v.source_text_hash"""
CLIP_JOIN = """LEFT JOIN candidate_vectors v ON v.candidate_id=c.candidate_id
               AND v.vector_type='clip' AND v.embedding_model=? AND v.embedding_dim=?
               AND typeof(v.vector_blob)='blob' AND length(v.vector_blob)=4*v.embedding_dim"""


def review_clip(row: sqlite3.Row) -> NDArray[np.float32] | None:
    blob = row["vector_blob"]
    if blob is None:
        return None
    # Version zero without a hash is the pre-fingerprint schema. For newer
    # vectors check the exact text used at ingestion without embedding it.
    if row["text_schema_version"] != 0 or row["source_text_hash"]:
        from app.services.candidate_vectors import (
            EMBEDDING_TEXT_SCHEMA_VERSION, build_candidate_embedding_text, embedding_text_hash,
        )

        if row["text_schema_version"] != EMBEDDING_TEXT_SCHEMA_VERSION:
            return None
        try:
            if row["source_text_hash"] != embedding_text_hash(build_candidate_embedding_text(row)):
                return None
        except (TypeError, ValueError, RecursionError):
            return None
    vec = np.frombuffer(blob, dtype=np.float32)
    if not np.isfinite(vec).all() or not np.any(vec):
        return None
    return np.asarray(l2_normalize(vec), dtype=np.float32)


def review_inputs(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[float, list[str]]:
    base = row["base_rag_similarity"]
    if not isinstance(base, (float, int)) or not math.isfinite(base):
        base = 0.5
    try:
        keys = json.loads(row["scenario_keys_json"] or "[]")
    except (TypeError, ValueError, RecursionError):
        keys = []
    # The scenario lookup also binds one profile-version parameter.
    if (not isinstance(keys, list) or len(keys) >= conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            or not all(isinstance(k, str) for k in keys)):
        keys = []
    return float(base), keys
