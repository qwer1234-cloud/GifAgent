"""Freeze five randomly sampled sources and publish a private short-action blind trial."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
import secrets

import numpy as np

from app.config import get
from app.quality_lab.lighthouse_engine import _duration
from app.quality_lab.lighthouse_store import LighthouseStore
from app.quality_lab.local_motion import BASE_POINTS, PROTOCOL, QUESTION, SLOTS, WINDOW, plan_windows, scan_motion
from app.runtime_lock import RuntimeLock
from app.services.lighthouse import DEFAULT_QUERY, _official_predictions


def save_json(path, value):
    temp = path.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def stamp(path):
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def freeze_sample(batch, source_dir):
    path = batch / "sample.json"
    if not path.exists():
        pool = sorted((p for p in source_dir.resolve().iterdir() if p.is_file() and p.suffix.lower() == ".mp4"),
                      key=lambda p: p.name.casefold())
        if len(pool) < 5:
            raise ValueError("at least five MP4 files are required")
        seed = secrets.randbits(63)
        selected = random.Random(seed).sample(pool, 5)
        save_json(path, {"seed": seed, "pool_size": len(pool), "population": [p.name for p in pool],
                         "paths": [str(p) for p in selected], "stamps": [stamp(p) for p in selected]})
    return json.loads(path.read_bytes())


def prepare_plan(video, source_stamp, folder, interval):
    if stamp(video) != source_stamp:
        raise ValueError(f"sampled file changed: {video.name}")
    folder.mkdir(exist_ok=True)
    predicted = folder / "lighthouse.json"
    if not predicted.exists():
        duration = _duration(video)
        proposals = _official_predictions(video, DEFAULT_QUERY, duration, folder)
        save_json(predicted, {"path": str(video), "stamp": source_stamp, "query": DEFAULT_QUERY,
                              "duration": duration, "proposals": proposals})
    prediction = json.loads(predicted.read_bytes())
    if (prediction["path"], prediction["stamp"], prediction["query"]) != (str(video), source_stamp, DEFAULT_QUERY):
        raise ValueError("shared proposal cache belongs to another source or query")
    scan = folder / "motion-v1.npy"
    if not scan.exists():
        changes = scan_motion(video, prediction["duration"])
        tmp = folder / "motion-v1.tmp"
        with tmp.open("wb") as stream:
            np.save(stream, changes, allow_pickle=False)
        tmp.replace(scan)
    changes = np.load(scan, allow_pickle=False)
    plan = plan_windows(prediction["duration"], interval, prediction["proposals"], changes)
    if stamp(video) != source_stamp:
        raise ValueError(f"sampled file changed during preparation: {video.name}")
    return plan


def publish(store, sample, plans, interval):
    frozen = json.dumps([PROTOCOL, sample, plans, interval], sort_keys=True, allow_nan=False).encode()
    batch_id = hashlib.sha256(frozen).hexdigest()
    sessions = []
    with store._connect() as db:
        for i, (name, source_stamp, plan) in enumerate(zip(sample["paths"], sample["stamps"], plans, strict=True)):
            video = Path(name)
            if stamp(video) != source_stamp:
                raise ValueError(f"sampled file changed before publication: {video.name}")
            sid = hashlib.sha256(f"{batch_id}:{i}".encode()).hexdigest()[:32]
            (store.root / sid).mkdir(exist_ok=True)
            slots = plan["slots"]
            windows = {arm.upper(): [{"start_s": s[arm] - WINDOW/2, "end_s": s[arm] + WINDOW/2, "score": 0}
                                     for s in slots] for arm in ("a", "b")}
            pairs = [{"A_index": j, "B_index": j, "id": secrets.token_hex(16), "flip": bool(secrets.randbits(1))}
                     for j, s in enumerate(slots) if s["a"] != s["b"]]
            secrets.SystemRandom().shuffle(pairs)
            meta = {**plan, "sample_interval": interval, "batch_id": batch_id, "batch_size": len(plans), "video_index": i}
            db.execute("""INSERT INTO sessions
                (id,source_path,source_size,source_mtime_ns,video_name,query,budget,protocol,extra_budget,
                 sampling_json,status,windows_json,pairs_json) VALUES(?,?,?,?,?,?,?,?,?,?,'ready',?,?)
                ON CONFLICT(id) DO NOTHING""",
                (sid, str(video), *source_stamp, video.name, QUESTION, BASE_POINTS, PROTOCOL, SLOTS,
                 json.dumps(meta), json.dumps(windows), json.dumps({"action": pairs})))
            sessions.append(sid)
    return sessions


def main(batch: Path, source_dir: Path):
    batch.mkdir(parents=True, exist_ok=True)
    with RuntimeLock(batch, exclusive=True):
        sample = freeze_sample(batch, source_dir)
        cfg = batch / "protocol.json"
        if not cfg.exists():
            save_json(cfg, {"protocol": PROTOCOL, "sample_interval": int(get("adaptive.sample_interval", 7))})
        frozen = json.loads(cfg.read_bytes())
        if frozen["protocol"] != PROTOCOL:
            raise ValueError("different protocol in this batch directory")
        windows = batch / "windows.json"
        signature = hashlib.sha256(json.dumps([sample, frozen], sort_keys=True).encode()).hexdigest()
        if windows.exists():
            snapshot = json.loads(windows.read_bytes())
            if snapshot["signature"] != signature:
                raise ValueError("frozen windows belong to another sample or protocol")
            plans = snapshot["plans"]
        else:
            plans = []
            for i, (value, fingerprint) in enumerate(zip(sample["paths"], sample["stamps"], strict=True)):
                print(f"Preparing video {i+1}/{len(sample['paths'])}", flush=True)
                plans.append(prepare_plan(Path(value), fingerprint, batch / str(i), frozen["sample_interval"]))
            save_json(windows, {"signature": signature, "plans": plans})
        ids = publish(LighthouseStore(root=batch / "lab"), sample, plans, frozen["sample_interval"])
        for i, (sid, plan) in enumerate(zip(ids, plans)):
            print(f"Video {i+1}: {sid}, {len(plan['slots']) - plan['unchanged']} blind pairs", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True, type=Path)
    parser.add_argument("--source-dir", required=True, type=Path)
    args = parser.parse_args()
    main(args.batch.resolve(), args.source_dir)
