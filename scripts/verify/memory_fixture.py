"""Small cross-film review history for an isolated test database."""
from __future__ import annotations

from pathlib import Path
import sqlite3

import numpy as np
from PIL import Image, ImageDraw

from app.services.preference_types import REQUIRED_EMBEDDING_DIM, REQUIRED_EMBEDDING_MODEL


def populate(conn: sqlite3.Connection, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for film in range(5):
        for pos, kind in enumerate((0, 1, 2) if film else (0, 1, 2, 0, 2)):
            cid = f"memory-{film}-{pos}"
            file = directory / (cid + ".webp")
            image = Image.new("RGB", (200, 116), ("#215563", "#ae543e", "#965d13")[kind])
            drawing = ImageDraw.Draw(image)
            x = 48 + kind * 46
            drawing.ellipse((x-24, 25, x+24, 73), fill="#e9f4e8")
            drawing.text((12, 86), f"Clip  {pos + 1}", fill="white", font_size=16)
            image.save(file)
            src = f"source-{film}"
            status = ("disliked", "neutral", "liked")[kind] if film else "candidate"
            # Make the target's timeline distinct from both original and suggested ranks.
            start = (pos if film else 4 - pos) * 2
            conn.execute(
                """INSERT INTO candidate_gifs(candidate_id,source_run_id,source_run_candidate_id,
                   source_video_sha256,source_video_path,start_sec,end_sec,
                   artifact_path,preview_path,final_score,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, "memory-fixture", cid, src, src + ".mp4", start, start + 1.5, str(file),
                 str(file), .53 - .005 * pos, status))
            v = np.zeros(REQUIRED_EMBEDDING_DIM, dtype=np.float32)
            v[kind] = 1
            conn.execute(
                """INSERT INTO candidate_vectors(candidate_id,vector_type,embedding_model,embedding_dim,
                   vector_blob,normalized) VALUES(?,'clip',?,?,?,1)""",
                (cid, REQUIRED_EMBEDDING_MODEL, REQUIRED_EMBEDDING_DIM, v.tobytes()))
            if film:
                conn.execute(
                    """INSERT INTO preference_events(event_id,target_type,target_id,rating,source_video_sha256)
                       VALUES(?,'candidate_gif',?,?,?)""",
                    ("event-" + cid, cid, ("dislike", "neutral", "like")[kind], src))
