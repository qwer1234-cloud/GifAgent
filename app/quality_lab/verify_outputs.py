"""Compare two completed video results and atomically publish the accepted copy.

Run with python -m app.quality_lab.verify_outputs --help. Both task databases,
their libraries, and the original export directories are opened read-only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from app.pipeline.stage_io import _read_upstream_manifest
from app.services.potplayer_bookmarks import PotPlayerBookmark, build_pbf_text
from app.task_engine.execution_models import ExecutionError
from app.task_engine.fingerprints import canonical_hash, fingerprint_video, sha256_file
from app.task_engine.result_snapshots import validate_materialize_result_pair

JsonObject = dict[str, Any]


def _open(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def _fields(row: JsonObject, *keys: str) -> JsonObject:
    return {key: row[key] for key in keys if key in row}


@dataclass
class VideoOutput:
    origin: JsonObject
    directory: Path
    media: dict[str, JsonObject]
    sidecars: dict[str, str]
    order: list[JsonObject]
    ranked: list[JsonObject]
    synthesized: list[JsonObject]
    library: dict[str, JsonObject]

    def index(self) -> JsonObject:
        return {key: getattr(self, key) for key in
                ("media", "sidecars", "order", "ranked", "synthesized", "library")}

    def evidence(self) -> JsonObject:
        return {
            "media": self.media,
            "bookmarks": {k: v for k, v in self.sidecars.items() if k.endswith(".pbf")},
            "result_file": self.origin["result_sha256"],
            "published_order": self.order,
            "rank_order": [_fields(c, "clip_id", "rank", "export_sequence") for c in self.ranked],
            "ranked_clips_and_text": self.ranked,
            "synthesized_clips_and_text": self.synthesized,
            "library_text": self.library,
            "synthesis_selection": [_fields(c, "start_ts", "end_ts", "best_frame_ts", "sampling_arm") for c in self.synthesized],
            "synthesis_text": [_fields(c, "caption", "emotional_core", "summary", "tags") for c in self.synthesized],
            "published_text": self.published_text(),
        }

    def published_text(self) -> JsonObject:
        return {cid: _fields(row, "vlm_summary", "tags") for cid, row in self.library.items()}


def load_video(db: Path, job: str, source: Path, source_sha: str, mode: str,
               *, pinned_result: str | None = None) -> VideoOutput:
    """Read the committed generation, verify physical files and collect ordered text."""
    source = source.resolve(strict=True)
    with closing(_open(db)) as conn:
        conn.execute("BEGIN")
        row = conn.execute("""
            SELECT v.video_id, v.fingerprint, j.config_json, sn.*
              FROM task_jobs j JOIN task_videos v ON j.job_id=v.job_id
              JOIN task_stages s ON v.video_id=s.video_id AND s.stage_name='materialize'
              JOIN task_result_snapshots sn ON s.stage_id=sn.stage_id AND s.result_generation=sn.generation
             WHERE j.job_id=? AND v.path=? AND v.status='succeeded' AND s.status='succeeded'
               AND sn.job_id=j.job_id AND sn.video_id=v.video_id AND sn.outcome='succeeded'
        """, (job, str(source))).fetchone()
        _require(row is not None, "Missing successful committed video result")
        assert row is not None
        config = json.loads(row["config_json"])
        _require(config["adaptive"]["sampling_mode"] == mode, "Wrong sampling mode")
        _require(row["fingerprint"] == fingerprint_video(source), "Source fingerprint changed")
        references: dict[str, list[JsonObject]] = defaultdict(list)
        for ref in conn.execute("""
            SELECT a.* FROM task_artifacts a JOIN task_stages s ON s.stage_id=a.stage_id
             WHERE a.job_id=? AND a.video_id=? AND s.status='succeeded' AND a.artifact_kind IN
               ('synthesize_manifest','rank_dedup_manifest','rank_candidate_ledger','gif_clip_manifest','result')
        """, (job, row["video_id"])):
            references[ref["artifact_kind"]].append(dict(ref))

    for name in ("result", "manifest"):
        raw = row[name + "_bytes"]
        _require(len(raw) == row[name + "_size"] and hashlib.sha256(raw).hexdigest() == row[name + "_sha256"],
                 "Damaged committed " + name)
    if pinned_result is not None:
        _require(pinned_result == row["result_sha256"], "Reference result differs from its pin")
    result = json.loads(row["result_bytes"])
    validate_materialize_result_pair(result, json.loads(row["manifest_bytes"]))
    _require(not (result["failed"] or result["cancelled"]), "Incomplete export")
    _require(Path(result["video_path"]).resolve() == source, "Result belongs to a different source")
    directory = Path(result["formal_export_dir"]).resolve(strict=True)
    _require(directory.is_relative_to(Path(config["export_base_dir"]).resolve()), "Invalid export directory")
    result_name = source.stem + "_result.json"
    for kind in ("synthesize_manifest", "rank_dedup_manifest", "result"):
        _require(len(references[kind]) == 1, "Expected one registered " + kind)
    ref = references["result"][0]
    _require(Path(ref["path"]).resolve() == directory / result_name and ref["sha256"] == row["result_sha256"],
             "Published result reference differs from snapshot")
    _require((directory / result_name).read_bytes() == row["result_bytes"], "Published result file changed")
    sidecars = {result_name: row["result_sha256"]}

    synth = _read_upstream_manifest(references, "synthesize_manifest", "synthesize")
    synth_clips = synth["clips"]
    _require(isinstance(synth_clips, list) and all(isinstance(clip, dict) for clip in synth_clips),
             "synthesize_manifest clips must be an array of objects")
    rank = _read_upstream_manifest(references, "rank_dedup_manifest", "rank_dedup")
    text_keys = ("start_ts", "end_ts", "best_frame_ts", "sampling_arm", "caption", "emotional_core", "summary", "tags")
    synthesized = [_fields(clip, *text_keys) for clip in synth_clips]
    ranked = [_fields(clip, "clip_id", "rank", "export_sequence", "final_score", *text_keys) for clip in rank["clips"]]
    media, library = {}, {}
    order = [_fields(clip, "clip_id", "gif_name", "start_ts", "end_ts", "rank", "export_sequence")
             for clip in result["succeeded"]]
    clip_refs = {ref["clip_id"]: ref for ref in references["gif_clip_manifest"]}
    clip_ids = {clip["clip_id"] for clip in order}
    _require(len(clip_refs) == len(references["gif_clip_manifest"]) and set(clip_refs) == clip_ids,
             "Export and clip manifests disagree")
    _require(len(ranked) == len(clip_ids) and {clip["clip_id"] for clip in ranked} == clip_ids,
             "Export and ranked clips disagree")
    for clip in result["succeeded"]:
        name, cid = clip["gif_name"], clip["clip_id"]
        path = Path(clip["formal_path"]).resolve(strict=True)
        _require(name == Path(name).name and path.parent == directory and name == path.name and name not in media,
                 "Duplicate or invalid export name")
        digest = sha256_file(path)
        _require(path.stat().st_size == clip["size_bytes"] and digest == clip["sha256"], "Damaged export: " + name)
        manifest = _read_upstream_manifest({"gif_clip_manifest": [clip_refs[cid]]}, "gif_clip_manifest", "gif_clip")
        _require(manifest["sha256"] == digest and manifest["parent_source"]["source_file_sha256"] == source_sha,
                 "Wrong media or source in clip manifest")
        media[name] = {"sha256": digest, "size": clip["size_bytes"]}
        library[cid] = manifest["library_text"]

    if config.get("adaptive", {}).get("potplayer_pbf_enabled", True) and order:
        name = source.stem + ".pbf"
        bookmarks = [PotPlayerBookmark(start_s=clip["start_ts"], end_s=clip["end_ts"], rank=clip["rank"],
                                       score=1.0, merged=False, caption="#" + clip["clip_id"][:8]) for clip in order]
        expected = b"\xff\xfe" + build_pbf_text(bookmarks).encode("utf-16-le")
        _require((directory / name).read_bytes() == expected, "Bookmark file differs from committed clip order")
        sidecars[name] = hashlib.sha256(expected).hexdigest()
    _require({p.name for p in directory.iterdir() if p.is_file()} == media.keys() | sidecars.keys(),
             "Unexpected file set in export directory")
    if library and config.get("adaptive", {}).get("library_ingest_enabled", True):
        with closing(_open(Path(config["database"]["path"]))) as conn:
            stored = conn.execute("""
                SELECT source_run_candidate_id, artifact_path, vlm_summary_json, tags_json
                  FROM candidate_gifs WHERE source_video_sha256=?
            """, (source_sha,))
            found = {}
            names = {clip["clip_id"]: clip["gif_name"] for clip in order}
            for cid, path, summary, tags in stored:
                if path and Path(path).parent == directory:
                    _require(cid not in found and names.get(cid) == Path(path).name, "Unexpected library entry")
                    found[cid] = (json.loads(summary), json.loads(tags))
            _require(found == {k: (v["vlm_summary"], v["tags"]) for k, v in library.items()},
                     "Library summaries or ordered tags differ from clip manifests")
    origin = dict(job=job, video=row["video_id"], database=str(db.resolve()), sampling=mode,
                  ranking=result["ranking_mode"], source=str(source), source_sha256=source_sha,
                  result_sha256=row["result_sha256"])
    return VideoOutput(origin, directory, media, sidecars, order, ranked, synthesized, library)


def _verify_copy(directory: Path, index: JsonObject) -> None:
    expected = {name: row["sha256"] for name, row in index["media"].items()} | index["sidecars"]
    _require({p.name for p in directory.iterdir()} == set(expected), "Published file set differs")
    for name, digest in expected.items():
        _require(sha256_file(directory / name) == digest, "Published SHA-256 differs: " + name)


def publish_comparison(reference: VideoOutput, candidate: VideoOutput | None, output: Path, *,
                       candidate_error: str | None = None, candidate_job: str | None = None) -> JsonObject:
    """Choose the complete video as one unit. An existing release is verified on retry."""
    _require(reference.origin["job"] != (candidate.origin["job"] if candidate else candidate_job),
             "Comparison requires distinct jobs")
    if candidate is not None:
        _require(reference.directory.resolve() != candidate.directory.resolve(),
                 "Comparison requires distinct export directories")
    baseline = reference.index()
    base_digests = {k: canonical_hash(v) for k, v in reference.evidence().items()}
    candidate_digests = {}
    if candidate is not None:
        for k in ("source", "source_sha256", "sampling", "ranking"):
            _require(reference.origin[k] == candidate.origin[k], "Incompatible comparison: " + k)
        candidate_digests = {k: canonical_hash(v) for k, v in candidate.evidence().items()}
        differences = [k for k in base_digests if base_digests[k] != candidate_digests[k]]
    else:
        _require(bool(candidate_error and candidate_job), "Missing candidate verification evidence")
        differences = ["candidate_integrity"]
    use_candidate = candidate is not None and not differences
    selected = candidate if use_candidate and candidate is not None else reference
    before_text = reference.published_text()
    after_text = candidate.published_text() if candidate else {}
    receipt = {
        "version": 1, "selected": "candidate" if use_candidate else "baseline", "differences": differences,
        "reference": reference.origin, "candidate": candidate.origin if candidate else {"job": candidate_job},
        "candidate_error": candidate_error, "baseline_count": len(reference.media),
        "candidate_count": len(candidate.media) if candidate else None,
        "matches_by_name_and_bytes": sum(candidate.media.get(k) == v for k, v in reference.media.items()) if candidate else None,
        "matches_by_bytes": (sum((Counter(x["sha256"] for x in reference.media.values())
                                  & Counter(x["sha256"] for x in candidate.media.values())).values()) if candidate else None),
        "matched_clip_texts": sum(after_text.get(k) == v for k, v in before_text.items()) if candidate else None,
        "common_clip_ids": len(reference.library.keys() & candidate.library.keys()) if candidate else None,
        "baseline_digests": base_digests, "candidate_digests": candidate_digests,
        "published_index_sha256": canonical_hash(baseline),
    }
    output = output.resolve()
    for bundle in (reference, candidate):
        if bundle is not None:
            directory = bundle.directory.resolve()
            _require(not (output.is_relative_to(directory) or directory.is_relative_to(output)), "Output overlaps inputs")
    output.parent.mkdir(parents=True, exist_ok=True)
    if not output.exists():
        with TemporaryDirectory(prefix="." + output.name + "-", dir=output.parent) as scratch:
            staging = Path(scratch) / "video"
            exports = staging / "exports"
            exports.mkdir(parents=True)
            try:
                for name in selected.media.keys() | selected.sidecars.keys():
                    shutil.copy2(selected.directory / name, exports / name)
                _verify_copy(exports, baseline)
            except (OSError, ValueError) as exc:
                if use_candidate:
                    return publish_comparison(reference, None, output, candidate_error=str(exc),
                                              candidate_job=selected.origin["job"])
                raise
            _write_json(staging / "index.json", selected.index())
            _write_json(staging / "receipt.json", receipt)
            try:
                staging.rename(output)
            except OSError:
                if not output.is_dir():
                    raise
    _require(json.loads((output / "receipt.json").read_bytes()) == receipt, "Conflicting accepted result")
    _require(canonical_hash(json.loads((output / "index.json").read_bytes())) == receipt["published_index_sha256"],
             "Published order or summaries differ")
    _verify_copy(output / "exports", baseline)
    return receipt


def verify_and_publish(*, baseline_db: Path, baseline_job: str, baseline_result_sha256: str,
                       candidate_db: Path, candidate_job: str, source: Path, source_sha256: str,
                       mode: str, output: Path, baseline_index_sha256: str | None = None) -> JsonObject:
    _require(baseline_job != candidate_job, "Comparison requires distinct jobs")
    _require(sha256_file(source) == source_sha256, "Source SHA-256 differs from original")
    reference = load_video(baseline_db, baseline_job, source, source_sha256, mode, pinned_result=baseline_result_sha256)
    if baseline_index_sha256 is not None:
        _require(canonical_hash(reference.index()) == baseline_index_sha256, "Baseline files, order or summaries changed")
    # A missing or active candidate is not a completed comparison.
    with closing(_open(candidate_db)) as conn:
        status = conn.execute("SELECT status FROM task_videos WHERE job_id=? AND path=?",
                              (candidate_job, str(source.resolve()))).fetchone()
    _require(status is not None and status[0] in ("succeeded", "failed", "needs_attention", "cancelled"),
             "Candidate video has not reached a terminal state")
    try:
        candidate = load_video(candidate_db, candidate_job, source, source_sha256, mode)
    except (KeyError, ValueError, OSError, sqlite3.Error, ExecutionError) as exc:
        return publish_comparison(reference, None, output, candidate_error=str(exc), candidate_job=candidate_job)
    return publish_comparison(reference, candidate, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("baseline-db", "candidate-db", "source", "output"):
        parser.add_argument("--" + flag, required=True, type=Path)
    for flag in ("baseline-job", "candidate-job", "baseline-result-sha256", "source-sha256", "mode"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--baseline-index-sha256", help="Previously verified digest of baseline files, order and summaries")
    receipt = verify_and_publish(**vars(parser.parse_args()))
    print(json.dumps({k: receipt[k] for k in ("selected", "differences", "baseline_count", "candidate_count")}))


if __name__ == "__main__":
    main()
