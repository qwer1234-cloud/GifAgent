"""Opt-in CPU Lighthouse profiling, independent of normal jobs and artifacts.

Run python -m scripts.lighthouse_timing synthetic --output trial.json.
See docs/lighthouse-timing.md for the accounting boundaries.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Any, TypedDict
from unittest.mock import patch


STAGES = ("queue", "discover", "sample", "vlm", "refine", "synthesize", "rank_dedup", "gif_clip", "materialize")
PARTS = ("worker_startup", "load", "ffmpeg", "encode", "predict", "stub_load", "stub_encode",
         "stub_predict", "worker_other", "merge", "extract", "sample_other")
WORKER = Path(__file__).with_name("_lighthouse_timing_worker.py").resolve()
Signature = dict[str, str | int | None]
Row = dict[str, Any]


class Attempt(TypedDict):
    duration_s: float | None
    failure: str | None
    state: str
    elapsed_ns: int
    stage_ns: dict[str, int | None]
    sample_ns: dict[str, int | None]
    chunks: list[Row]
    frames: int | None
    dark_dropped: int | None
    missing_frames: int | None


@dataclass(frozen=True)
class Runtime:
    home: Path
    python: Path
    checkpoint: Path | None = None
    slowfast: Path | None = None

    @property
    def synthetic(self) -> bool:
        return self.checkpoint is None


def _sum(values: Iterable[int | None]) -> int | None:
    observed = [v for v in values if v is not None]
    return sum(observed) if observed else None


def _remaining(elapsed: int, parts: Iterable[int | None]) -> int:
    remaining = elapsed - (_sum(parts) or 0)
    if remaining < 0:
        raise ValueError("Overlapping or inconsistent timing samples")
    return remaining


def _digest(data: object) -> str:
    raw = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def _temporary_settings(root: Path) -> Iterator[None]:
    """Prevent the CLI's lazy pipeline import from loading a user's YAML."""
    config = root / "settings.json"
    config.write_text(json.dumps({"database": {"path": str(root / "unused.db")}}), encoding="utf-8")
    previous = os.environ.get("GIFAGENT_CONFIG")
    os.environ["GIFAGENT_CONFIG"] = str(config)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("GIFAGENT_CONFIG", None)
        else:
            os.environ["GIFAGENT_CONFIG"] = previous


def _worker(video: Path, query: str, duration: float, work: Path,
            runtime: Runtime, row: Attempt) -> list[Row]:
    if not runtime.synthetic and os.environ.get("RELEASE_SMOKE_ROOT"):
        raise ValueError("Real models are unavailable in offline verification")
    request = {"video": str(video), "query": query, "duration": duration, "synthetic": runtime.synthetic,
               "checkpoint": str(runtime.checkpoint), "slowfast": str(runtime.slowfast)}
    env = dict(os.environ, LIGHTHOUSE_DEVICE="cpu", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TMP=str(work), TEMP=str(work), TMPDIR=str(work),
               HOME=str(runtime.home), USERPROFILE=str(runtime.home), LOCALAPPDATA=str(runtime.home),
               XDG_CACHE_HOME=str(runtime.home / ".cache"), TORCH_HOME=str(runtime.home / ".cache/torch"))
    parts = row["sample_ns"]
    row["failure"] = "worker_start"
    start = perf_counter_ns()
    try:
        completed = subprocess.run(
            [str(runtime.python), "-B", str(WORKER)], input=json.dumps(request).encode(),
            cwd=work, env=env, capture_output=True, timeout=max(300, math.ceil(duration * 12)),
        )
    except subprocess.TimeoutExpired:
        row["failure"] = "worker_timeout"
        raise
    finally:
        wall = perf_counter_ns() - start
        # A process that cannot send a complete timing record still consumed time.
        parts["worker_other"] = wall
    row["failure"] = "worker_output"
    data = json.loads(completed.stdout)
    prefix = "stub_" if runtime.synthetic else ""
    startup = data["ready_ns"] - start
    if not 0 <= startup <= wall:
        raise ValueError("Inconsistent worker clock")
    measured: dict[str, int | None] = {"worker_startup": startup, prefix + "load": data["load_ns"]}
    chunks = data["chunks"]
    for part in ("ffmpeg", "encode", "predict"):
        field = part + "_ns"
        label = part if part == "ffmpeg" else prefix + part
        measured[label] = _sum(chunk[field] for chunk in chunks)
        if label != part:
            for chunk in chunks:
                chunk[label + "_ns"] = chunk.pop(field)
    measured["worker_other"] = _remaining(wall, measured.values())
    parts.update(measured)
    row["chunks"] = chunks
    if completed.returncode or data["failure"]:
        row["failure"] = data["failure"] if data["failure"] in {"load", "ffmpeg", "encode", "predict"} else "worker"
        raise RuntimeError("Lighthouse diagnostic worker failed")
    proposals = data["proposals"]
    if data["encoded"] != len(chunks) or not isinstance(proposals, list):
        raise ValueError("Incomplete worker response")
    row["failure"] = "sample"
    return proposals


def _signature(manifest: Row, proposals: list[Row] | None) -> Signature:
    # Kept in memory only. Two output directories never share artifact paths.
    return {
        "proposals": _digest(proposals) if proposals is not None else None,
        "sampling_arms": _digest(manifest["sampling_arms"]),
        "retained_points": _digest(manifest["timestamps"]),
        "frame_bytes": (_digest([hashlib.sha256(Path(p).read_bytes()).hexdigest()
                                 for p in manifest["frame_paths"]]) if manifest["frame_paths"] else None),
        "dark_dropped": manifest["dark_dropped"],
    }


def profile_attempt(video: Path, work: Path, runtime: Runtime,
                    cfg: Row) -> tuple[Attempt, Signature | None]:
    """Run the existing discover and sample stages in an isolated CLI process."""
    if work.is_symlink() or not work.is_dir() or any(work.iterdir()):
        raise ValueError("Use an empty, dedicated work directory")
    from app.pipeline import timing
    from app.pipeline.stage_manifests import _load_manifest
    from app.pipeline.stages.discover import _stage_discover
    from app.pipeline.stages.sample import _stage_sample
    from app.services import lighthouse
    from app.services.stage_timing import StageTimings

    stages: dict[str, int | None] = dict.fromkeys(STAGES)
    parts: dict[str, int | None] = dict.fromkeys(PARTS)
    row: Attempt = {
        "duration_s": None, "failure": "discover", "stage_ns": stages, "sample_ns": parts,
        "state": "failed", "elapsed_ns": 0, "chunks": [], "frames": None,
        "dark_dropped": None, "missing_frames": None,
    }
    planner = lighthouse.plan_lighthouse_union
    proposals: list[Row] | None = None
    signature = None

    def predict(path: Path, query: str, duration: float, directory: Path) -> list[Row]:
        nonlocal proposals
        proposals = _worker(path, query, duration, directory, runtime, row)
        return proposals

    def merge(*args: Any, **kwargs: Any) -> dict[str, list[float]]:
        row["failure"] = "merge"
        start = perf_counter_ns()
        try:
            result = planner(*args, **kwargs)
        finally:
            parts["merge"] = perf_counter_ns() - start
        row["failure"] = "sample"
        return result

    collector = StageTimings()
    with (redirect_stdout(io.StringIO()), patch.object(timing, "_TIMINGS", collector),
          patch.object(lighthouse, "_official_predictions", predict),
          patch.object(lighthouse, "plan_lighthouse_union", merge)):
        sample_start = None
        start = perf_counter_ns()
        try:
            # A file can disappear between passes. Keep the earlier results and
            # count this as a failed discovery subject to the normal retry limit.
            video = video.resolve(strict=True)
            discovered = _stage_discover(str(video), str(work), cfg)
            duration = discovered["duration_s"]
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("No positive duration")
            row["duration_s"] = duration
            row["failure"] = "sample"
            sample_start = perf_counter_ns()
            _stage_sample(str(video), str(work / "frames"), str(work), cfg,
                          {"discover_manifest": discovered["_artifacts"]})
            row["failure"] = None
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # Keep an anonymous failed attempt, including its elapsed wall time.
            # Do not retry inside the stage or print an exception with filenames.
            row["failure"] = row["failure"] or "sample"
        end = perf_counter_ns()
    row["elapsed_ns"] = end - start
    stages["discover"] = (sample_start if sample_start is not None else end) - start
    if sample_start is not None:
        sample_ns = end - sample_start
        stages["sample"] = sample_ns
        extract = collector.to_dict().get("totals_ms", {}).get("extract")
        if extract is not None:
            parts["extract"] = round(extract * 1_000_000)
        parts["sample_other"] = _remaining(sample_ns, parts.values())
    if row["failure"] is None:
        manifest = _load_manifest(str(work), "sample")
        points: set[float] = set().union(*manifest["sampling_arms"].values())
        row["frames"] = manifest["frame_count"]
        row["dark_dropped"] = manifest["dark_dropped"]
        row["missing_frames"] = len(points) - manifest["frame_count"] - manifest["dark_dropped"]
        if row["missing_frames"]:
            row["failure"] = "incomplete_frames"
        else:
            if duration < 2:
                row["state"] = "too_short"
            elif not points:
                row["state"] = "no_points"
            else:
                row["state"] = "sampled" if row["frames"] else "all_dark"
            signature = _signature(manifest, proposals)
    return row, signature


def _summary(runs: list[Row]) -> Row | None:
    if not runs:
        return None
    attempts = [attempt for run in runs for attempt in run["attempts"]]
    failed = [a for a in attempts if a["failure"] is not None]
    groups = {key: {name: _sum(a[key][name] for a in attempts) for name in fields}
              for key, fields in (("stage_ns", STAGES), ("sample_ns", PARTS))}
    return {
        "sources": len({r["source"] for r in runs}), "runs": len(runs),
        "worker_attempts": sum(a["sample_ns"]["worker_other"] is not None for a in attempts),
        "output_drifts": sum(_drift(r) for r in runs),
        "failed_runs": sum(r["attempts"][-1]["failure"] is not None for r in runs),
        "failed_attempts": len(failed), "retries": len(attempts) - len(runs),
        "failed_attempts_ns": sum(a["elapsed_ns"] for a in failed),
        "successful_attempts_ns": sum(a["elapsed_ns"] for a in attempts if a["failure"] is None),
        "retry_attempts_ns": sum(a["elapsed_ns"] for r in runs for a in r["attempts"][1:]),
        "fallback_count": None, "elapsed_ns": sum(a["elapsed_ns"] for a in attempts), **groups,
    }


def summarize(runs: list[Row]) -> Row:
    """Separate first/repeat; exclude one longest source, not one longest attempt."""
    durations: dict[str, set[float]] = {}
    for run in runs:
        durations.setdefault(run["source"], set()).update(
            a["duration_s"] for a in run["attempts"] if a["duration_s"] is not None)
    # An unreadable file or changing source cannot be ranked reliably by duration.
    longest = None
    if durations and all(len(d) == 1 for d in durations.values()):
        longest = max(durations, key=lambda source: max(durations[source]))
    result: Row = {"longest_source": longest}
    for label in ("all", "first", "repeat"):
        group = [r for r in runs if label == "all" or r["kind"] == label]
        result[label] = {
            "all": _summary(group),
            "longest": _summary([r for r in group if r["source"] == longest]) if longest else None,
            "without_longest": _summary([r for r in group if r["source"] != longest]) if longest else None,
        }
    return result


def _drift(run: Row) -> bool:
    return any(v is False for v in (run["matches_first"] or {}).values())


def run_batch(videos: Sequence[Path], runtime: Runtime, cfg: Row, directory: Path,
              *, runs: int = 2, retries: int = 0) -> Row:
    if not videos or runs < 1 or retries < 0:
        raise ValueError("Need at least one input and one pass, with a nonnegative retry limit")
    rows: list[Row] = []
    reference: dict[str, Signature | None] = {}
    started = perf_counter_ns()
    for number in range(1, runs + 1):
        for index, video in enumerate(videos, 1):
            source = f"V{index:02d}"
            attempts = []
            for _ in range(retries + 1):
                with TemporaryDirectory(dir=directory) as work:
                    attempt, signature = profile_attempt(video, Path(work), runtime, cfg)
                attempts.append(attempt)
                if attempt["failure"] is None:
                    break
            match = None
            original = reference.get(source)
            if number == 1:
                reference[source] = signature
            elif original is not None and signature is not None:
                match = {k: None if v is None and original[k] is None else v == original[k]
                         for k, v in signature.items()}
            rows.append({"source": source, "pass": number, "kind": "first" if number == 1 else "repeat",
                         "duration_s": attempt["duration_s"], "retries": len(attempts) - 1, "fallback": None,
                         "elapsed_ns": sum(a["elapsed_ns"] for a in attempts),
                         "attempts": attempts, "matches_first": match})
    wall = perf_counter_ns() - started
    summary = summarize(rows)
    elapsed = summary["all"]["all"]["elapsed_ns"]
    return {
        "schema_version": 1, "scope": "discover_and_lighthouse_sample", "unit": "ns",
        "device": "cpu", "predictor": "synthetic" if runtime.synthetic else "local",
        "new_worker_per_attempt": True, "system_cache_controlled": False,
        "settings": {k: cfg[k] for k in ("sampling_mode", "sample_interval", "frame_extract_workers",
                                        "min_brightness") if k in cfg},
        "runs": rows, "summary": summary, "batch_wall_ns": wall, "batch_other_ns": _remaining(wall, [elapsed]),
        "ok": all(r["attempts"][-1]["failure"] is None and not _drift(r) for r in rows),
    }


def make_fixture(path: Path, seconds: int) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi",
                    "-i", f"testsrc2=size=160x90:rate=4:duration={seconds}", "-an", "-c:v", "libx264",
                    "-preset", "veryfast", "-pix_fmt", "yuv420p", str(path)],
                   check=True, capture_output=True, timeout=120)


def _prepare(args: argparse.Namespace, root: Path) -> tuple[list[Path], Runtime]:
    home = root / "home"
    home.mkdir()
    if args.mode == "synthetic":
        videos = [root / f"{i}.mp4" for i in range(len(args.seconds))]
        for path, seconds in zip(videos, args.seconds, strict=True):
            make_fixture(path, seconds)
        return videos, Runtime(home, Path(sys.executable))
    if os.environ.get("RELEASE_SMOKE_ROOT") or os.getenv("LIGHTHOUSE_DEVICE", "cpu").strip().lower() != "cpu":
        raise ValueError("measure requires the local CPU environment outside offline tests")
    inputs = [*args.video, args.python, args.checkpoint, args.slowfast, args.clip_weights]
    if any(p.as_posix().startswith("//") or not p.is_file() for p in inputs):
        raise ValueError("All measure inputs must be explicit local files")
    videos = [p.resolve() for p in args.video]
    if len(set(videos)) != len(videos):
        raise ValueError("Use --runs to repeat a video")
    local_clip = home / ".cache/clip/ViT-B-32.pt"
    local_clip.parent.mkdir(parents=True)
    shutil.copyfile(args.clip_weights, local_clip)
    return videos, Runtime(home, args.python.resolve(), args.checkpoint.resolve(), args.slowfast.resolve())


def print_summary(report: Row) -> None:
    def seconds(value: int | None) -> str:
        return "      -" if value is None else f"{value / 1e9:7.3f}"

    prefix = "stub_" if report["predictor"] == "synthetic" else ""
    print(f"CPU {report['predictor']} | seconds | new process per worker call | - = unmeasured")
    if prefix:
        print("Load, encode and predict use the deterministic stub. Real model timings are unavailable.")
    for run in report["runs"]:
        last = run["attempts"][-1]
        state = last["failure"] or last["state"]
        if _drift(run):
            state = "output_drift"
        duration = run["duration_s"] if run["duration_s"] is not None else "-"
        print(f"{run['source']}  pass {run['pass']}  duration {duration}  elapsed {seconds(run['elapsed_ns'])}  "
              f"{run['retries']} retries  {state}")
    print("scope                  total   probe   start    load  ffmpeg  encode predict   merge extract   other")
    for label in ("first", "repeat"):
        for scope, group in report["summary"][label].items():
            if not group:
                continue
            parts = group["sample_ns"]
            values = [group["elapsed_ns"], group["stage_ns"]["discover"], parts["worker_startup"],
                      parts[prefix + "load"], parts["ffmpeg"], parts[prefix + "encode"], parts[prefix + "predict"],
                      parts["merge"], parts["extract"], _sum((parts["sample_other"], parts["worker_other"]))]
            print(f"{label + '/' + scope:22}" + " ".join(seconds(v) for v in values))
    print("PASS" if report["ok"] else "FAILED or unequal sampling output")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    synthetic = commands.add_parser("synthetic", help="Generate disposable test videos with a model stub")
    synthetic.add_argument("--seconds", type=int, nargs="+", default=[12, 232])
    measure = commands.add_parser("measure", help="Use explicitly provided files and a local CPU predictor")
    measure.add_argument("--video", type=Path, action="append", required=True)
    for flag in ("python", "checkpoint", "slowfast", "clip-weights"):
        measure.add_argument("--" + flag, type=Path, required=True)
    for command in (synthetic, measure):
        command.add_argument("--output", type=Path, required=True)
        command.add_argument("--runs", type=int, default=2)
        command.add_argument("--retries", type=int, default=0)
        command.add_argument("--sample-interval", type=int, default=7)
        command.add_argument("--frame-workers", type=int, default=6)
    args = parser.parse_args(argv)
    if min(args.runs, args.sample_interval, args.frame_workers, *getattr(args, "seconds", [])) < 1 or args.retries < 0:
        parser.error("Durations, runs, interval and workers must be positive. Retries must be nonnegative.")
    output = args.output
    if output.exists() or output.is_symlink() or not output.parent.is_dir():
        parser.error("Use a new report filename in an existing directory")
    cfg = {"sampling_mode": "lighthouse_union", "frame_extract_workers": args.frame_workers,
           "sample_interval": args.sample_interval, "min_brightness": 10}
    try:
        with TemporaryDirectory(prefix="gifagent-timing-") as directory:
            root = Path(directory)
            videos, runtime = _prepare(args, root)
            with _temporary_settings(root):
                report = run_batch(videos, runtime, cfg, root, runs=args.runs, retries=args.retries)
        with output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.error("Check explicit inputs, CPU mode, FFmpeg, output destination and timing integrity")
    print_summary(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
