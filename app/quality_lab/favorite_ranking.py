"""Freeze a local paired top-ten ranking test before collecting any votes."""
import hashlib
import json
from pathlib import Path
import secrets
from typing import Any

import numpy as np

from app.quality_lab.favorite_verdict import (
    PROTOCOL as PROTOCOL,
    RankingVerdict as RankingVerdict,
    ranking_verdict as ranking_verdict,
)
from app.quality_lab.lighthouse_store import LighthouseStore
from app.services.favorite_rank_math import REVISION, order_candidates, percentiles

LIMIT = 10


def publish_batch(batch: Path, cache_name: str = "vectors") -> None:
    bank = (batch / "favorites.json").read_bytes()
    refs = json.loads(bank)
    vectors = batch / cache_name
    reference_matrix = np.stack([np.load(vectors / (r["id"] + ".npy")) for r in refs])
    store = LighthouseStore(root=batch / "lab")
    sample = (batch / "sample.json").read_bytes()
    paths = json.loads(sample)["paths"]
    digest = hashlib.sha256(PROTOCOL.encode() + REVISION.encode() + sample + bank)
    digest.update(reference_matrix.tobytes())
    for i in range(len(paths)):
        manifest = (batch / str(i) / "windows.json").read_bytes()
        digest.update(manifest)
        for j in range(len(json.loads(manifest)["windows"])):
            digest.update((vectors / f"v{i}-{j}.npy").read_bytes())
    batch_id = digest.hexdigest()
    for i, name in enumerate(paths):
        folder = batch / str(i)
        video = Path(name)
        stat = video.stat()
        stamp = [stat.st_size, stat.st_mtime_ns]
        if json.loads((folder / "source.json").read_text(encoding="utf8")) != [name, stamp]:
            raise ValueError("video changed since candidate selection")
        baseline = json.loads((folder / "windows.json").read_text(encoding="utf8"))
        wins = baseline["windows"]
        order: list[int] = []
        scores: list[float] = []
        if wins:
            candidates = np.stack([np.load(vectors / f"v{i}-{j}.npy") for j in range(len(wins))])
            order, scores = order_candidates([w["score"] for w in wins], candidates, reference_matrix,
                                             [r["source"] for r in refs])
        k = min(LIMIT, len(wins))
        pairs = [{"rank": r + 1, "A_index": r, "B_index": order[r],
                  "id": secrets.token_hex(16), "flip": bool(secrets.randbits(1))}
                 for r in range(k) if order[r] != r]
        meta = dict(baseline_times=baseline["times"], depth=k, candidates=len(wins), unchanged=k-len(pairs),
                    bank_size=len(refs), sources=len({r["source"] for r in refs}),
                    bank_digest=hashlib.sha256(bank).hexdigest(), revision=REVISION,
                    b_order=order, preference_scores=scores, batch_id=batch_id, batch_size=len(paths))
        signature = json.dumps([PROTOCOL, name, stamp, wins, meta], sort_keys=True).encode()
        sid = hashlib.sha256(signature).hexdigest()[:32]
        (store.root / sid).mkdir(mode=0o700, exist_ok=True)
        with store._connect() as db:
            db.execute("""INSERT INTO sessions
                (id,source_path,source_size,source_mtime_ns,video_name,query,budget,protocol,extra_budget,
                 sampling_json,status,windows_json,pairs_json) VALUES(?,?,?,?,?,?,?,?,?,?,'ready',?,?)
                 ON CONFLICT(id) DO NOTHING""",
                (sid, name, *stamp, video.name, "如果只能保留一个，你更希望哪个片段排在这个位置？",
                 len(baseline["times"]), PROTOCOL, 0, json.dumps(meta),
                 json.dumps({"A": wins, "B": wins}), json.dumps({"rank": pairs})))
        print(i + 1, sid, "candidates", len(wins), "depth", k, "changed", len(pairs), flush=True)


def batch_verdict(store: LighthouseStore, session_id: str) -> dict[str, Any]:
    """Release a cross-video decision only once every session has been judged."""
    from app.quality_lab.lighthouse_store import SessionNotFound
    with store._connect() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT sampling_json FROM sessions WHERE id=? AND protocol=?", (session_id, PROTOCOL)).fetchone()
        if not row:
            raise SessionNotFound(session_id)
        target = json.loads(row["sampling_json"])
        scores, top3 = [], {"A": 0, "B": 0}
        for session in db.execute("SELECT id,pairs_json,sampling_json FROM sessions WHERE protocol=?", (PROTOCOL,)):
            meta = json.loads(session["sampling_json"])
            if meta["batch_id"] != target["batch_id"]:
                continue
            pairs = json.loads(session["pairs_json"])["rank"]
            votes = db.execute("SELECT pair_id,choice FROM votes WHERE session_id=? AND mode='rank'", (session["id"],)).fetchall()
            if len(votes) == len(pairs):
                verdict = ranking_verdict(pairs, votes, meta["depth"])
                scores.append(verdict["discounted_net"])
                for side in top3:
                    top3[side] += verdict["top3_wins"][side]
    total = target["batch_size"]
    if len(scores) != total:
        return {"completed": len(scores), "videos": total}
    net = sum(scores) / total
    favor_b = sum(score > 1e-9 for score in scores)
    return {"completed": total, "videos": total, "net": net, "favor_b": favor_b, "top3": top3,
            "trial": net > 0 and 2 * favor_b > total and top3["B"] > top3["A"]}


if __name__ == "__main__":
    import sys
    publish_batch(Path(sys.argv[1]), *sys.argv[2:])
