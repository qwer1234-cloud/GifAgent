"""Offline CPU diagnostics use generated media, the real FFmpeg calls and no model."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

from app.pipeline import timing
from app.pipeline.stage_manifests import _load_manifest
from app.pipeline.stages.discover import _stage_discover
from app.pipeline.stages.sample import _stage_sample
from app.services import lighthouse
from app.services.stage_timing import StageTimings
from scripts import _lighthouse_timing_worker as probe
from scripts import lighthouse_timing as cli
from scripts import lighthouse_worker as worker


CFG = {"sampling_mode": "lighthouse_union", "sample_interval": 7,
       "min_brightness": 10, "frame_extract_workers": 4}


def _check_partition(row):
    assert sum(v for v in row["stage_ns"].values() if v is not None) == row["elapsed_ns"]
    assert sum(v for v in row["sample_ns"].values() if v is not None) == (row["stage_ns"]["sample"] or 0)
    assert all(v is None or (type(v) is int and v >= 0)
               for part in ("stage_ns", "sample_ns") for v in row[part].values())
    for stage in ("queue", "rank_dedup", "gif_clip", "materialize"):
        assert row["stage_ns"][stage] is None
    for real in ("load", "encode", "predict"):
        assert row["sample_ns"][real] is None


def test_observation_preserves_real_chunk_transcodes_union_and_frame_bytes(tmp_path, monkeypatch):
    source = tmp_path / "private-name.mp4"
    cli.make_fixture(source, 232)
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    monkeypatch.setenv("LIGHTHOUSE_DEVICE", "cpu")
    original = worker._load_model
    planner, prediction = lighthouse.plan_lighthouse_union, lighthouse._official_predictions
    collector = timing.current_timings()
    uninstrumented = []

    def baseline(video, query, duration, work):
        rows = worker.run(video, duration, query, None, None, work)
        uninstrumented.extend(rows)
        return rows

    with (patch.object(worker, "_load_model", lambda *_: probe.SyntheticPredictor()),
          patch.object(lighthouse, "_official_predictions", baseline),
          patch.object(timing, "_TIMINGS", StageTimings())):
        discover = _stage_discover(str(source), str(old), CFG)
        _stage_sample(str(source), str(old / "frames"), str(old), CFG, {"discover_manifest": discover["_artifacts"]})
    row, signature = cli.profile_attempt(source, new, cli.Runtime(tmp_path, Path(sys.executable)), CFG)
    assert row["failure"] is None
    _check_partition(row)
    assert [(c["start_s"], c["length_s"]) for c in row["chunks"]] == [(0, 120), (110, 120), (220, 12)]
    for phase in ("ffmpeg", "stub_encode", "stub_predict"):
        assert row["sample_ns"][phase] == sum(c[f"{phase}_ns"] for c in row["chunks"])
    assert all(row["sample_ns"][k] is not None for k in ("worker_startup", "stub_load", "merge", "extract"))
    before, after = (_load_manifest(str(path), "sample") for path in (old, new))
    assert row["sample_ns"]["extract"] == round(after["timings"]["totals_ms"]["extract"] * 1_000_000)
    assert signature == cli._signature(before, uninstrumented)
    assert before["frame_count"] == after["frame_count"] > 0
    assert before["sampling_arms"] == after["sampling_arms"] and before["timestamps"] == after["timestamps"]
    assert before["dark_dropped"] == after["dark_dropped"]
    for a, b in zip(before["frame_paths"], after["frame_paths"], strict=True):
        assert Path(a).name == Path(b).name and Path(a).read_bytes() == Path(b).read_bytes()
    assert worker._load_model is original
    assert lighthouse.plan_lighthouse_union is planner and lighthouse._official_predictions is prediction
    assert timing.current_timings() is collector


def test_cli_first_repeat_longest_and_missing_phases_are_explicit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("LIGHTHOUSE_DEVICE", "cuda")  # Synthetic fixture alone selects CPU.
    monkeypatch.setenv("GIFAGENT_CONFIG", "private-existing-settings")
    output = tmp_path / "report.json"
    args = ["synthetic", "--output", str(output), "--seconds", "1", "12"]
    assert cli.main(args) == 0
    assert cli.os.environ["GIFAGENT_CONFIG"] == "private-existing-settings"
    assert cli.os.environ["LIGHTHOUSE_DEVICE"] == "cuda"
    terminal = capsys.readouterr().out
    assert "first/without_longest" in terminal and "repeat/longest" in terminal and "seconds" in terminal
    raw = output.read_bytes()
    result = json.loads(raw)
    assert result["new_worker_per_attempt"] and not result["system_cache_controlled"]
    assert len(result["runs"]) == 4
    summary = result["summary"]
    assert summary["longest_source"] == "V02"
    assert result["batch_wall_ns"] == summary["all"]["all"]["elapsed_ns"] + result["batch_other_ns"]
    for group in summary["first"], summary["repeat"]:
        assert group["longest"]["elapsed_ns"] + group["without_longest"]["elapsed_ns"] == group["all"]["elapsed_ns"]
        for part in group.values():
            _check_partition(part)
        assert group["without_longest"]["sample_ns"]["worker_startup"] is None
        assert group["longest"]["sample_ns"]["worker_startup"] is not None
        assert group["all"]["worker_attempts"] == 1
    for row in result["runs"]:
        assert row["fallback"] is None and not row["retries"]
        assert len(row["attempts"]) == 1
        _check_partition(row["attempts"][0])
        if row["source"] == "V01":
            assert row["attempts"][0]["state"] == "too_short"
            assert row["attempts"][0]["chunks"] == []
        else:
            assert row["attempts"][0]["state"] == "sampled"
        if row["kind"] == "repeat":
            assert not cli._drift(row)
            if row["source"] == "V01":
                assert row["matches_first"]["proposals"] is None
                assert row["matches_first"]["frame_bytes"] is None
            else:
                assert all(row["matches_first"].values())
        else:
            assert row["matches_first"] is None
    assert str(tmp_path.name).encode() not in raw and b".mp4" not in raw and b".jpg" not in raw
    assert lighthouse.DEFAULT_QUERY.encode() not in raw
    assert list(tmp_path.iterdir()) == [output]
    with pytest.raises(SystemExit, match="2"):
        cli.main(args)
    assert output.read_bytes() == raw


def test_failed_attempts_are_costed_once_without_emitting_source_details(tmp_path):
    private = tmp_path / "private-film-106.mp4"
    private.write_bytes(b"no video")
    cfg = dict(CFG, task_api_key="unrelated-secret", database_path=str(private))
    report = cli.run_batch([private], cli.Runtime(tmp_path, Path(sys.executable)), cfg,
                           tmp_path, runs=1, retries=1)
    assert not report["ok"] and private.name not in json.dumps(report)
    assert "unrelated-secret" not in json.dumps(report)
    row = report["runs"][0]
    assert [x["failure"] for x in row["attempts"]] == ["discover", "discover"]
    summary = report["summary"]
    assert summary["longest_source"] is None and summary["repeat"]["all"] is None
    group = summary["first"]["all"]
    assert group["failed_attempts"] == 2 and group["retries"] == 1 and group["failed_runs"] == 1
    assert group["elapsed_ns"] == group["failed_attempts_ns"] == sum(x["elapsed_ns"] for x in row["attempts"])
    assert group["retry_attempts_ns"] == row["attempts"][1]["elapsed_ns"]
    assert group["stage_ns"]["sample"] is None
    _check_partition(group)


def test_missing_input_on_repeat_preserves_the_successful_pass(tmp_path, monkeypatch):
    source = tmp_path / "first-only.mp4"
    moved = tmp_path / "moved.mp4"
    cli.make_fixture(source, 1)
    original = cli.profile_attempt

    def move_after_first(*args):
        result = original(*args)
        if source.is_file():
            source.rename(moved)
        return result

    monkeypatch.setattr(cli, "profile_attempt", move_after_first)
    report = cli.run_batch([source], cli.Runtime(tmp_path, Path(sys.executable)), CFG,
                           tmp_path, runs=2, retries=1)
    first, repeat = report["runs"]
    assert not report["ok"] and first["attempts"][0]["state"] == "too_short"
    assert [a["failure"] for a in repeat["attempts"]] == ["discover", "discover"]
    assert report["summary"]["repeat"]["all"]["retry_attempts_ns"] == repeat["attempts"][1]["elapsed_ns"]
    assert moved.is_file() and source.name not in json.dumps(report)
    _check_partition(report["summary"]["all"]["all"])


def test_failed_second_chunk_retains_partial_timings_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LIGHTHOUSE_DEVICE", "cpu")
    video = tmp_path / "movie.mp4"
    cli.make_fixture(video, 125)
    existing = tmp_path / "lighthouse_chunk.mp4"
    existing.write_bytes(b"protected")
    count = 0

    def encode(self, path):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("private text")
        return b"first"

    monkeypatch.setattr(probe.SyntheticPredictor, "encode_video", encode)
    before = worker._load_model, worker.subprocess
    response = probe.observe({"synthetic": True, "video": str(video), "duration": 125, "query": "private"})
    assert response["failure"] == "encode" and "proposals" not in response
    assert len(response["chunks"]) == 2 and response["encoded"] == 1
    assert response["chunks"][0]["predict_ns"] is not None
    last = response["chunks"][1]
    assert last["ffmpeg_ns"] is not None and last["encode_ns"] is not None and last["predict_ns"] is None
    assert existing.read_bytes() == b"protected" and not list(tmp_path.glob("chunks-*"))
    assert "private" not in json.dumps(response)
    assert before == (worker._load_model, worker.subprocess)


def test_output_drift_fails_even_after_successful_retry(tmp_path, monkeypatch):
    observations = iter([("worker", None), (None, {"proposals": "x"}), (None, {"proposals": "y"})])

    def attempt(*args):
        failure, signature = next(observations)
        return {"failure": failure, "duration_s": 5, "elapsed_ns": 1,
                "stage_ns": dict.fromkeys(cli.STAGES) | {"discover": 1},
                "sample_ns": dict.fromkeys(cli.PARTS)}, signature

    monkeypatch.setattr(cli, "profile_attempt", attempt)
    report = cli.run_batch(["V01"], cli.Runtime(tmp_path, Path(sys.executable)), CFG, tmp_path, retries=1)
    assert not report["ok"] and report["runs"][1]["matches_first"] == {"proposals": False}
    assert report["summary"]["first"]["all"]["retries"] == 1
    assert report["summary"]["all"]["all"]["failed_runs"] == 0
    assert report["summary"]["first"]["without_longest"] is None


@pytest.mark.parametrize("filename", ["discover_manifest.json", "sample_manifest.json", "lighthouse_chunk.mp4"])
def test_direct_probe_never_reuses_existing_output(tmp_path, filename):
    existing = tmp_path / filename
    existing.write_bytes(b"protected")
    with pytest.raises(ValueError, match="empty"):
        cli.profile_attempt(existing, tmp_path, cli.Runtime(tmp_path, Path(sys.executable)), CFG)
    assert existing.read_bytes() == b"protected" and list(tmp_path.iterdir()) == [existing]


def test_dark_frames_are_reported_without_being_treated_as_failed_decodes(tmp_path):
    source = tmp_path / "dark.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi",
                    "-i", "color=black:size=160x90:rate=4:duration=6", "-c:v", "libx264", str(source)],
                   timeout=20, check=True)
    work = tmp_path / "trial"
    work.mkdir()
    row, _ = cli.profile_attempt(source, work, cli.Runtime(tmp_path, Path(sys.executable)), CFG)
    assert row["state"] == "all_dark" and row["failure"] is None
    assert row["frames"] == row["missing_frames"] == 0 and row["dark_dropped"] > 0


def test_unreadable_samples_fail_even_if_the_stage_retains_no_frames(tmp_path, monkeypatch):
    from app.pipeline.stages import sample

    monkeypatch.setattr(sample, "extract_frames", lambda *args, **kwargs: [])
    output = tmp_path / "missing.json"
    assert cli.main(["synthetic", "--output", str(output), "--seconds", "7", "--runs", "1"]) == 1
    report = json.loads(output.read_bytes())
    row = report["runs"][0]["attempts"][0]
    assert row["failure"] == "incomplete_frames" and row["missing_frames"] > 0
    assert row["frames"] == 0 and not report["ok"]


@pytest.mark.parametrize("retries", [0, 1])
def test_cli_preserves_timeout_and_only_retries_when_selected(tmp_path, monkeypatch, retries):
    original = subprocess.run
    launches = []

    def intercept(command, **options):
        if str(cli.WORKER) in command:
            launches.append(options["cwd"])
            if len(launches) == 1:
                raise subprocess.TimeoutExpired("sensitive test detail", 300)
        return original(command, **options)

    monkeypatch.setattr(subprocess, "run", intercept)
    output = tmp_path / "timeout.json"
    result = cli.main(["synthetic", "--seconds", "8", "--runs", "1", "--retries", str(retries),
                       "--output", str(output)])
    assert result == (0 if retries else 1)
    raw = output.read_text(encoding="utf-8")
    assert "sensitive" not in raw
    data = json.loads(raw)
    attempts = data["runs"][0]["attempts"]
    assert len(attempts) == len(set(launches)) == 1 + retries
    assert all(not p.exists() for p in launches)
    assert attempts[0]["failure"] == "worker_timeout"
    assert attempts[0]["sample_ns"]["worker_startup"] is None
    assert attempts[0]["sample_ns"]["worker_other"] is not None
    for attempt in attempts:
        _check_partition(attempt)
    group = data["summary"]["first"]["all"]
    assert group["failed_attempts"] == 1
    assert group["elapsed_ns"] == group["failed_attempts_ns"] + group["successful_attempts_ns"]
    if retries:
        assert attempts[1]["failure"] is None
        assert group["retry_attempts_ns"] == group["successful_attempts_ns"]


def test_rejects_double_counting_and_implicit_real_inputs(tmp_path):
    with pytest.raises(ValueError, match="Overlapping"):
        cli._remaining(10, [5, None, 6])
    output = tmp_path / "not-written.json"
    with pytest.raises(SystemExit, match="2"):
        cli.main(["measure", "--output", str(output)])
    with pytest.raises(ValueError, match="one input"):
        cli.run_batch([], None, CFG, tmp_path)
    with pytest.raises(SystemExit, match="2"):
        cli.main(["synthetic", "--seconds", "0", "--output", str(output)])
    with pytest.raises(RuntimeError, match="local weights"):
        probe._offline("urllib.Request", ())
    assert not output.exists()
