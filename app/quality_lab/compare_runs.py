"""Explain differences in a quality-first experiment, without publishing anything.

Run with python -m app.quality_lab.compare_runs EXPERIMENT [--mode timed] [--video V03].
Inputs are the experiment's input-digests.json, baseline-pins.json and completed
jobs, including their registered manifests, export files and library databases.
Only counts and changed field names are emitted, never captions or media paths.
Rank and per-clip field comparisons use the same clip ID, which can depend on
candidate order. Exports are also matched independently by window and bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.pipeline.ranking import _clip_embedding_text
from app.pipeline.stage_io import _read_upstream_manifest
from app.quality_lab.dedup_comparison import compare_traces
from app.quality_lab.verify_outputs import VideoOutput, _open, load_video
from app.task_engine.fingerprints import canonical_hash

Row = dict[str, Any]
STAGES = ("sample", "vlm", "refine", "synthesize", "rank_dedup")
ANCHOR = ("sampling_arm", "start_ts", "end_ts", "best_frame_ts")


@dataclass
class Run:
    output: VideoOutput
    stages: dict[str, Row]
    result: Row
    embedding_counts: list[int] | None


def _embedding_counts(path: Path) -> list[int] | None:
    # Historical rank manifests lack this count. Logs are supplemental only.
    if not path.is_file():
        return None
    matches = re.findall(r"Embedding dedup: (\d+) -> (\d+) clips",
                         path.read_text(encoding="utf-8", errors="replace"))
    return list(map(int, matches[0])) if len(matches) == 1 else None


def read_run(db: Path, job: str, source: Row, mode: str, pin: str | None = None) -> Run:
    path = Path(source["path"])
    output = load_video(db, job, path, source["sha256"], mode, pinned_result=pin)
    refs: dict[str, list[Row]] = defaultdict(list)
    with closing(_open(db)) as conn:
        conn.execute("BEGIN")
        video = output.origin["video"]
        snapshot = conn.execute("""
            SELECT sn.result_sha256 FROM task_stages s JOIN task_result_snapshots sn
              ON sn.stage_id=s.stage_id AND sn.generation=s.result_generation
             WHERE sn.job_id=? AND sn.video_id=? AND s.video_id=sn.video_id
               AND s.stage_name='materialize' AND s.status='succeeded' AND sn.outcome='succeeded'
        """, (job, video)).fetchall()
        if len(snapshot) != 1 or snapshot[0][0] != output.origin["result_sha256"]:
            raise ValueError("Committed result changed during comparison")
        for row in conn.execute("""
            SELECT a.* FROM task_artifacts a JOIN task_stages s
              ON a.stage_id=s.stage_id AND a.video_id=s.video_id AND a.stage_name=s.stage_name
             WHERE a.job_id=? AND a.video_id=? AND s.status='succeeded'
               AND s.stage_name IN ('sample','vlm','refine','synthesize','rank_dedup')
        """, (job, video)):
            refs[row["artifact_kind"]].append(dict(row))
    kinds = [stage + "_manifest" for stage in STAGES]
    for kind in [*kinds, "rank_candidate_ledger"]:
        if len(refs[kind]) != 1:
            raise ValueError(f"Expected one registered {kind}")
    stages = {stage: _read_upstream_manifest(refs, stage + "_manifest", stage) for stage in STAGES}
    frames = {row["artifact_id"]: row for row in refs["sample_frames"]}
    for entry in stages["sample"]["frame_entries"]:
        ref = frames.get(entry["artifact_id"])
        if not ref or ref["path"] != entry["path"] or not ref["sha256"]:
            raise ValueError("Missing or inconsistent registered sample frame")
        entry["sha256"] = ref["sha256"]
    raw = (output.directory / (path.stem + "_result.json")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != output.origin["result_sha256"]:
        raise ValueError("Published result changed during comparison")
    log = Path(refs["rank_dedup_manifest"][0]["path"]).with_name("stage.log")
    return Run(output, stages, json.loads(raw), _embedding_counts(log))


def _strip_paths(frame: Row) -> Row:
    return {k: v for k, v in frame.items() if k not in ("path", "frame_path", "artifact_id")}


def _match(left: list[Row], right: list[Row], keys: tuple[str, ...],
           *fields: str) -> Row:
    """Pair by exact identity with multiplicity. Reordering is a separate signal."""
    def identities(rows: list[Row]) -> list[tuple[Any, ...]]:
        return [tuple(row.get(k) for k in keys) for row in rows]

    a, b = identities(left), identities(right)
    common = (Counter(a) & Counter(b)).total()
    result: Row = dict(baseline=len(a), candidate=len(b), common=common, same_order=a == b)
    def values(rows: list[Row], ids: list[tuple[Any, ...]], field: str) -> Counter[tuple[Any, ...]]:
        counts: Counter[tuple[Any, ...]] = Counter()
        for key, row in zip(ids, rows, strict=True):
            selected = row if field == "record" else {k: row[k] for k in (field,) if k in row}
            counts[key, canonical_hash(selected)] += 1
        return counts

    for field in fields:
        result[field + "_changed"] = common - (values(left, a, field) & values(right, b, field)).total()
    return result


def _frames(old: Run, new: Run, stage: str) -> Row:
    a, b = old.stages[stage], new.stages[stage]
    field = "frame_entries" if stage == "sample" else "frames"
    compared = _match([_strip_paths(f) for f in a[field]], [_strip_paths(f) for f in b[field]],
                      ("timestamp",), "record")
    compared["same_arms"] = a.get("sampling_arms") == b.get("sampling_arms")
    if stage == "sample":
        compared["same_grid"] = a["timestamps"] == b["timestamps"]
    return compared


def _rank(old: Run, new: Run) -> Row:
    def by_id(run: Run) -> dict[str, Row]:
        rows = run.stages["rank_dedup"]["clips"]
        result = {r["clip_id"]: r for r in rows}
        if len(rows) != len(result):
            raise ValueError("Duplicate ranked clip")
        return result

    def new_midpoints(run: Run) -> set[str]:
        upstream = {f["timestamp"] for f in run.stages["synthesize"]["scored_frames"]}
        return {c["clip_id"] for c in run.stages["rank_dedup"]["clips"]
                if c.get("best_frame") and c["best_frame_ts"] not in upstream
                and abs(c["best_frame_ts"] - (c["start_ts"] + c["end_ts"]) / 2) < 1e-6}

    a, b = by_id(old), by_id(new)
    common = a.keys() & b.keys()
    midpoint = new_midpoints(old) & new_midpoints(new)
    changed_frames = {k for k in common if _strip_paths(a[k].get("best_frame") or {})
                      != _strip_paths(b[k].get("best_frame") or {})}
    return {
        "after_action": [r.stages["rank_dedup"]["action_guard"].get("output") for r in (old, new)],
        "embedding_log": [old.embedding_counts, new.embedding_counts],
        "before_quality": [r.stages["rank_dedup"]["quality_moe"].get("input_count") for r in (old, new)],
        "common": len(common),
        "rank_changed": sum(a[k]["rank"] != b[k]["rank"] for k in common),
        "score_changed": sum(a[k].get("final_score") != b[k].get("final_score") for k in common),
        "best_frame_changed": len(changed_frames),
        "common_new_midpoint": len(midpoint),
        "midpoint_record_changed": len(midpoint & changed_frames),
        "midpoint_embedding_text_changed": sum(_clip_embedding_text(a[k]) != _clip_embedding_text(b[k])
                                               for k in midpoint),
    }


def _changed_keys(a: Row, b: Row) -> list[str]:
    return sorted(k for k in a.keys() | b.keys() if k not in a or k not in b or a[k] != b[k])


def _changed_by_clip(old: Run, new: Run, field: str) -> dict[str, int]:
    before, after = ({x["clip_id"]: x for x in r.result[field]} for r in (old, new))
    changes = Counter(key for cid in before.keys() & after.keys()
                      for key in _changed_keys(before[cid], after[cid]))
    return dict(sorted(changes.items()))


def _same_exports(left: VideoOutput, right: VideoOutput) -> Row:
    """Compare the same source window and bytes even if a legacy ID moved.

    Match repeated windows with multiplicity for coverage, but never invent a
    one-to-one attribution for ambiguous ranks, IDs or scores.
    """
    def group(output: VideoOutput) -> dict[tuple[Any, ...], list[Row]]:
        groups: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
        ranked = {row["clip_id"]: row for row in output.ranked}
        for row in output.order:
            digest = output.media[row["gif_name"]]["sha256"]
            groups[row["start_ts"], row["end_ts"], digest].append(ranked[row["clip_id"]])
        return groups

    before, after = group(left), group(right)
    keys = before.keys() & after.keys()
    common = sum(min(len(before[k]), len(after[k])) for k in keys)
    pairs = [(before[k][0], after[k][0]) for k in keys if len(before[k]) == len(after[k]) == 1]
    return {
        "common": common,
        "unique_pairs": len(pairs),
        "ambiguous": common - len(pairs),
        "id_changed": sum(a["clip_id"] != b["clip_id"] for a, b in pairs),
        "rank_changed": sum(a["rank"] != b["rank"] for a, b in pairs),
        "score_changed": sum(a.get("final_score") != b.get("final_score") for a, b in pairs),
    }


def compare(old: Run, new: Run) -> Row:
    left, right = old.output, new.output
    if left.origin["job"] == right.origin["job"]:
        raise ValueError("Independent jobs required")
    if left.directory.resolve() == right.directory.resolve():
        raise ValueError("Independent export directories required")
    for key in ("source", "source_sha256", "sampling", "ranking"):
        if left.origin[key] != right.origin[key]:
            raise ValueError(f"Incompatible {key}")
    a, b = left.evidence(), right.evidence()
    differences = [k for k in a if canonical_hash(a[k]) != canonical_hash(b[k])]
    frames = {s: _frames(old, new, s) for s in ("sample", "vlm", "refine")}
    synthesis = _match(left.synthesized, right.synthesized, ANCHOR, "summary", "tags", "record")
    ranking = _rank(old, new)
    trace = compare_traces(old.stages["rank_dedup"], new.stages["rank_dedup"], left.origin["sampling"])
    if trace is not None:
        ranking["dedup_trace"] = trace
    checks = {s: x["same_order"] and x["same_arms"] and x.get("same_grid", True)
              and not x["record_changed"] for s, x in frames.items()}
    checks["synthesize"] = synthesis["same_order"] and not synthesis["record_changed"]
    # Best-frame detail and gate counts are diagnostic evidence, even when
    # the stricter publication contract compares only the projected fields.
    checks["rank_dedup"] = (
        "ranked_clips_and_text" not in differences
        and not ranking["best_frame_changed"]
        and not ranking["midpoint_embedding_text_changed"]
        and (trace is None or trace.get("identical", True))
        and all(ranking[k][0] == ranking[k][1] for k in ("after_action", "before_quality"))
    )
    checks["materialize"] = not differences
    hashes = [Counter(v["sha256"] for v in r.media.values()) for r in (left, right)]
    return {
        "first_observed_difference": next((s for s, ok in checks.items() if not ok), None),
        **frames, "synthesize": synthesis, "rank_dedup": ranking,
        "exports": {"baseline": len(left.media), "candidate": len(right.media),
                    "same_bytes": (hashes[0] & hashes[1]).total(),
                    "same_name_and_bytes": sum(right.media.get(k) == v for k, v in left.media.items()),
                    "same_window_and_bytes": _same_exports(left, right),
                    "changed_result_fields": _changed_keys(old.result, new.result),
                    "changed_fields_on_common_clips": _changed_by_clip(old, new, "succeeded"),
                    "changed_terminal_fields": _changed_by_clip(old, new, "gif_clip_terminal_statuses")},
        "strict_differences": differences,
    }


def audit(root: Path, mode: str | None = None, video: str | None = None) -> dict[str, Row]:
    inputs = json.loads((root / "input-digests.json").read_bytes())
    pins = json.loads((root / "baseline-pins.json").read_bytes())
    sources = {s["id"]: s for s in inputs["files"]}
    if not sources or len(sources) != len(inputs["files"]) or (video and video not in sources):
        raise ValueError("Missing or duplicate video ID")
    if not pins or (mode and mode not in pins):
        raise ValueError("Missing sampling mode")
    report: dict[str, Row] = {}
    for name, pin in pins.items():
        if mode and name != mode:
            continue
        cell = Path(inputs["run_root"]) / ("candidate_" + name)
        job = json.loads((cell / "run.json").read_bytes())["job_id"]
        report[name] = {}
        for key, source in sources.items():
            if video and key != video:
                continue
            digest = pin["result_sha256"][key]
            if not isinstance(digest, str) or not digest:
                raise ValueError("Missing baseline pin")
            baseline = read_run(Path(pin["db"]), pin["job_id"], source, name, digest)
            candidate = read_run(cell / "data/task_state.db", job, source, name)
            report[name][key] = compare(baseline, candidate)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", type=Path)
    parser.add_argument("--mode")
    parser.add_argument("--video")
    args = parser.parse_args()
    print(json.dumps(audit(args.experiment, args.mode, args.video), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
