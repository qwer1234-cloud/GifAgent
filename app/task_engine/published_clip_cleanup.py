"""Retire encoded work files only after a complete published snapshot commits."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from app.task_engine.fingerprints import sha256_file
from app.task_engine.result_snapshots import ResultSnapshotPayload
from app.task_engine.stages import StageContext

log = logging.getLogger(__name__)


def retire_published_gifs(context: StageContext, snapshot: ResultSnapshotPayload) -> None:
    """Check the entire video before removing any of its registered GIF files."""
    doc = json.loads(snapshot.result_bytes)
    if snapshot.outcome != "succeeded" or doc["failed"] or doc["cancelled"]:
        return
    refs = (context.inputs or {}).get("gif_file", ())
    published = {entry["clip_id"]: entry for entry in doc["succeeded"]}
    if not refs or len(refs) != len(published) or set(published) != {r.clip_id for r in refs}:
        return
    work = Path(context.config.get("task_work_dir") or "data/task_work").absolute()
    export = Path(context.config.get("export_base_dir") or "data/exports/adaptive_test").resolve()
    remove = []
    for ref in refs:
        entry = published[ref.clip_id]
        source = Path(ref.path).absolute()
        formal = Path(entry["formal_path"]).resolve(strict=True)
        # Only remove plain GIFs in this specific stage's private exports tree.
        if (ref.job_id != context.job_id or ref.video_id != context.video_id
                or ref.stage_name != "gif_clip" or not ref.stage_id
                or Path(ref.stage_id).name != ref.stage_id or ref.stage_id in (".", "..")
                or source.suffix.lower() not in {".gif", ".webp"} or source.resolve(strict=True) != source
                or not source.is_relative_to(work / "gif_clip" / ref.stage_id / "exports")
                or not formal.is_relative_to(export) or formal.is_relative_to(work)
                or formal == source or ref.sha256 != entry["sha256"]
                or ref.size_bytes != entry["size_bytes"]):
            return
        if (formal.stat().st_size != ref.size_bytes or source.stat().st_size != ref.size_bytes
                or sha256_file(formal) != ref.sha256 or sha256_file(source) != ref.sha256):
            log.warning("Keeping GIF work files for video %s: copy verification failed", context.video_id)
            return
        remove.append(source)
    for path in remove:
        path.unlink()
