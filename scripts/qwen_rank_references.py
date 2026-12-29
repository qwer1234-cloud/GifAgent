"""Freeze verified favorite paths, remove duplicate content and held-out sources."""
import hashlib
import json
import sqlite3
import sys
import unicodedata
from pathlib import Path

from scripts.qwen_rank_candidates import save


def normalized_name(path):
    path = Path(path)
    base = path.stem if path.suffix.lower() in {".mp4", ".mkv", ".wmv", ".mov", ".avi", ".webm", ".m4v"} else path.name
    name = unicodedata.normalize("NFKC", base).casefold()
    return "".join(ch for ch in name if ch.isalnum())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main(batch, db):
    samples = [Path(s) for s in json.loads((batch / "sample.json").read_text())["paths"]]
    excluded_names = {normalized_name(p) for p in samples}
    excluded_hashes = {digest(p) for p in samples}
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute("""
            SELECT f.candidate_id, f.full_path, c.artifact_path, c.source_video_path, c.source_video_sha256
            FROM favorite_gifs f JOIN candidate_gifs c USING(candidate_id) ORDER BY f.candidate_id
        """).fetchall()
    refs, seen = [], set()
    for cid, full, artifact, source, source_hash in rows:
        if not source_hash or not source or source_hash in excluded_hashes or normalized_name(source) in excluded_names:
            continue
        for value in (full, artifact):
            if value and Path(value).is_file():
                file = Path(value)
                checksum = digest(file)
                if checksum not in seen:
                    seen.add(checksum)
                    refs.append(dict(id=cid, path=str(file.resolve()), source=source_hash, digest=checksum))
                break
    if len({r["source"] for r in refs}) < 3:
        raise ValueError("need references from three distinct known sources")
    save(batch / "favorites.json", refs)
    print(len(refs), "references from", len({r["source"] for r in refs}), "sources", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
