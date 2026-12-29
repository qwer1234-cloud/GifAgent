"""Read only the explicitly pinned optimization snapshot. Never resolve media paths."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import numpy as np

from app.services.agent_memory import EDIT_DIM, MOTION_DIM
from app.services.agent_memory.library import ratings
from app.services.agent_memory.motion_cache import VERSION, unpack
from app.services.agent_memory.ranking import Candidate
from app.services.preference_types import REQUIRED_EMBEDDING_DIM
from app.services.review_vectors import CLIP_FIELDS, CLIP_JOIN, ReviewProfile, review_clip


PINS = {
    "snapshot.json": "86999805cb3c9aa720a6657c0ac581d3ca7578b582a6fa5dcc4b921e227bd256",
    "cohort.json": "36aa49bbcda8597974bdf8e1936a3b22034e623de79e964854bb0251cd1a3a12",
    "replay.sqlite3": "2c4e0f2b41a8a0921a5a71b3974dc54ac72dea4f66ea8229a247f4e602ba6eea",
    "replay.sqlite3.agent-motion.sqlite3": "95dd3f0835e7e1cf3ed83474eae8e1c6b270b346e8e219139017bdadd06126d0",
}


@dataclass(frozen=True)
class Clip:
    item: Candidate
    label: str
    start_us: int
    end_us: int
    first_us: int
    effective_us: int
    last_us: int


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _read(directory: Path, name: str) -> bytes:
    path = directory / name
    require(not path.is_symlink() and path.is_file(), "Missing or linked snapshot input: " + name)
    if name.endswith(".sqlite3"):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = path.with_name(name + suffix)
            require(not sidecar.exists() and not sidecar.is_symlink(), "Expected an inactive snapshot")
    data = path.read_bytes()
    require(sha256(data).hexdigest() == PINS[name], "Snapshot digest changed: " + name)
    return data


def _stamp(value: str) -> int:
    dt = datetime.fromisoformat(value)
    require(dt.utcoffset() is not None, "Feedback timestamp lacks a timezone")
    return round(dt.timestamp() * 1_000_000)


def _memory_db(payload: bytes) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.deserialize(payload)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def load(directory: Path) -> list[Clip]:
    """Authenticate bytes before parsing, keep SQLite in RAM, reuse the actual rating and vector gates."""
    header = json.loads(_read(directory, "snapshot.json"))
    require(header["replay"] == PINS["replay.sqlite3"] and header["cohort"] == PINS["cohort.json"],
            "Optimization snapshot differs")
    data = json.loads(_read(directory, "cohort.json"))
    meta = {r["id"]: r for r in data}
    require(len(data) == len(meta) == 1930 and len({r["source"] for r in data}) == 53 and
            len({r["group"] for r in data}) == 52 and
            Counter(r["label"] for r in data) == {"favorite": 39, "like": 824, "neutral": 902, "dislike": 165},
            "Unexpected optimization population")
    with closing(_memory_db(_read(directory, "replay.sqlite3.agent-motion.sqlite3"))) as db:
        motion = {cid: (sha, unpack(blob)) for cid, sha, blob in db.execute(
            "SELECT candidate_id,sha256,features FROM motion WHERE version=?", (VERSION,))}
    require(motion.keys() == meta.keys(), "Incomplete motion snapshot")
    with closing(_memory_db(_read(directory, "replay.sqlite3"))) as db:
        labels = ratings(db)
        require(labels == {cid: r["label"] for cid, r in meta.items()}, "Rating ledger disagrees with snapshot")
        activity: dict[str, list[int]] = defaultdict(list)
        for cid, src, stamp, undone in db.execute(
            "SELECT target_id,source_video_sha256,created_at,undone_at FROM preference_events "
            "WHERE target_type='candidate_gif'"
        ):
            require(cid in meta and src == meta[cid]["source"], "Inconsistent event source")
            activity[cid].append(_stamp(stamp))
            if undone:
                activity[cid].append(_stamp(undone))
        require(activity.keys() == meta.keys() and all(
            min(ts) == meta[k]["first"] and max(ts) == meta[k]["effective"] for k, ts in activity.items()
        ), "Unexpected event boundaries")
        # Creating the bookmark and recording the paired vote need not be simultaneous.
        for cid, created in db.execute("SELECT candidate_id,created_at FROM favorite_gifs"):
            require(labels.get(cid) == "favorite", "Unlinked favorite")
            activity[cid].append(_stamp(created))
        profile = ReviewProfile()
        clips = []
        for row in db.execute(
            f"SELECT {CLIP_FIELDS},c.source_video_sha256,c.final_score,c.start_sec,c.end_sec "
            f"FROM candidate_gifs c {CLIP_JOIN}", (profile.model, profile.dim)
        ):
            cid = row["candidate_id"]
            record = meta[cid]
            checksum, features = motion[cid]
            vector = review_clip(row)
            require(checksum == record["sha"] and features is not None and vector is not None and
                    row["source_video_sha256"] == record["source"] and row["final_score"] == record["current"],
                    "Unexpected clip, score or feature snapshot")
            item = Candidate(cid, record["source"], record["current"], vector, features, record["group"])
            clips.append(Clip(item, labels[cid], round(row["start_sec"] * 1_000_000),
                              round(row["end_sec"] * 1_000_000), min(activity[cid]), record["effective"],
                              max(activity[cid])))
        require({c.item.candidate_id for c in clips} == meta.keys() and len(clips) == len(meta),
                "Missing or duplicated optimization rows")
    return clips


def demo() -> list[Clip]:
    """A tiny deterministic fixture with aliases, late activity, ties and a missing channel."""
    rows = []
    for film, group in enumerate((1, 2, 2, 3, 4, 5, 6, 7), 1):
        for pos in range(13):
            kind = pos % 3
            text = np.zeros(REQUIRED_EMBEDDING_DIM, dtype=np.float32)
            text[kind] = 1
            dynamics = np.array([kind] * MOTION_DIM + [pos % 4] * EDIT_DIM, dtype=np.float32)
            # The last film is text-only, and the penultimate has an unscored item.
            item = Candidate(f"fixture-{film}-{pos}", str(film),
                             None if (film, pos) == (7, 12) else .7 - (pos // 2) * .004,
                             text, None if film == 8 else dynamics, str(group))
            label = "favorite" if pos == 11 else ("dislike", "neutral", "like")[kind]
            event = 100 * group + pos
            first = pos * 8_000_000
            rows.append(Clip(item, label, first, first + (4 + kind) * 1_000_000, event, event,
                             500 if film == 3 and pos == 1 else event))
    return rows
