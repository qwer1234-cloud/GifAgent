from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.pipeline.quality_bridge import _assert_quality_source_unchanged
from app.task_engine.adaptive_adapter import run_adaptive_stage


def test_independent_validation_rejects_same_size_and_mtime_rewrite(tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"first")
    original = video.stat()
    digest = hashlib.sha256(b"first").hexdigest()
    assessment = {"provenance": {"source_file_sha256": digest}}
    assert _assert_quality_source_unchanged(str(video), assessment) == digest

    video.write_bytes(b"other")
    os.utime(video, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(ValueError, match="quality source changed"):
        _assert_quality_source_unchanged(str(video), assessment)


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_standalone_stage_ignores_stale_handoff_from_a_file(tmp_path):
    from app.pipeline import export_source

    stale = tmp_path / "old-handoff.json"
    stale.write_text("[]")
    with stale.open("rb") as stream:
        result = subprocess.run([
            sys.executable, "-c",
            "from app.pipeline.export_source import inherited_export_source\n"
            "with inherited_export_source('video.mp4') as facts: print(facts)",
        ], stdin=stream, capture_output=True, text=True,
            env={**os.environ, export_source._HANDOFF: "1"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "None"


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_child_cannot_reuse_handoff_without_live_kernel_handle(tmp_path):
    import msvcrt
    from app.pipeline import export_source

    video = tmp_path / "video.mp4"
    video.write_bytes(b"replacement")
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(json.dumps([123456789, "0" * 64, 10.0, False]).encode("ascii"))
        handle = msvcrt.get_osfhandle(reader.fileno())
        os.set_handle_inheritable(handle, True)
        startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
        result = subprocess.run([
            sys.executable, "-c",
            "import sys\nfrom app.pipeline.export_source import inherited_export_source\n"
            "with inherited_export_source(sys.argv[1]) as facts: print(facts)", str(video),
        ], startupinfo=startup, capture_output=True, text=True,
            env={**os.environ, export_source._HANDOFF: str(handle)})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "None"


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_redirected_stage_keeps_source_when_startup_helper_consumes_stdin(tmp_path, monkeypatch):
    from app.pipeline import export_source

    video = tmp_path / "source.mp4"
    video.write_bytes(b"verified")
    digest = hashlib.sha256(b"verified").hexdigest()
    rank = tmp_path / "rank.json"
    rank.write_text(json.dumps({"clips": [{"clip_id": "x", "quality_assessment": {
        "provenance": {"source_file_sha256": digest}}}]}))
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"rank_dedup_manifest": [{"path": str(rank)}]}))
    monkeypatch.setattr(export_source, "probe_export_duration", lambda _, **_kw: 4.0)
    env = os.environ.copy()
    log = tmp_path / "stage.log"
    with export_source.export_child_options(video, inputs, "x", "job", "vid", env) as options:
        with log.open("wb") as output:
            # WSL endpoint discovery runs before the stage handler and forwards stdin.
            options = dict(options)
            if "input" not in options:
                options["stdin"] = subprocess.DEVNULL
            cmd = [sys.executable, "-c",
                   "import subprocess, sys\n"
                   "subprocess.run([sys.executable, '-c', 'import sys; sys.stdin.buffer.read()'], check=True)\n"
                   "sys.stdin = None\n"  # Windowed launchers can have no Python stdin.
                   "from app.pipeline.export_source import inherited_export_source\n"
                   "with inherited_export_source(sys.argv[1]) as source: print(source.sha256 if source else None)",
                   str(video)]
            subprocess.run(cmd, check=True, env=env, stdout=output, stderr=subprocess.STDOUT,
                           creationflags=subprocess.CREATE_NO_WINDOW, **options)
    assert log.read_text().strip() == digest


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_direct_run_hashes_once_and_checks_every_ranked_clip(tmp_path, monkeypatch):
    from app.pipeline import direct, export_source, quality_bridge
    from tests.test_adaptive_direct_transition import _run_direct_pipeline_fixture

    # Supply unequal per-clip provenance through a legacy rank manifest.
    # The normal Direct loop still resolves and validates its artifact refs.
    original_rank = direct._stage_rank_dedup
    def rank_with_provenance(*args, **kwargs):
        result = original_rank(*args, **kwargs)
        rank_path = Path(result["_artifacts"][0]["path"])
        rank = json.loads(rank_path.read_bytes())
        assert len(rank["clips"]) == 2
        rank["schema_version"] = 1
        for clip, digest in zip(rank["clips"], [hashlib.sha256(b"direct-source").hexdigest(), "0" * 64]):
            clip["quality_assessment"] = {"provenance": {"source_file_sha256": digest}}
        rank_path.write_text(json.dumps(rank), encoding="utf-8")
        return result

    monkeypatch.setattr(direct, "_stage_rank_dedup", rank_with_provenance)
    reads = []
    for module, name in ((export_source, "_hash_source"), (quality_bridge, "_stable_source_sha256")):
        original = getattr(module, name)
        def count(*args, _original=original, **kwargs):
            reads.append(None)
            return _original(*args, **kwargs)
        monkeypatch.setattr(module, name, count)
    errors = []
    stage = direct._stage_gif_clip
    def observe_error(*args, **kwargs):
        with pytest.raises(PermissionError), (tmp_path / "source.mp4").open("r+b"):
            pass
        try:
            return stage(*args, **kwargs)
        except ValueError as exc:
            errors.append(str(exc))
            raise
    monkeypatch.setattr(direct, "_stage_gif_clip", observe_error)
    with pytest.raises(SystemExit) as exit_info:
        _run_direct_pipeline_fixture(tmp_path, monkeypatch, max_output=2)
    assert exit_info.value.code == 1
    assert len(list((tmp_path / "exports").glob("*.webp"))) == 1
    assert errors == ["quality source changed after assessment"]
    assert len(reads) == 1
    (tmp_path / "source.mp4").write_bytes(b"the completed Direct batch released its lease")


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_concurrent_legacy_children_probe_once_and_do_not_hash(tmp_path, monkeypatch):
    from app.pipeline import export_source

    video = tmp_path / "source.mp4"
    video.write_bytes(b"legacy")
    rank = tmp_path / "rank.json"
    rank.write_text(json.dumps({"clips": [
        {"clip_id": "c1"}, {"clip_id": "c2", "quality_assessment": {
            "provenance": {"source_file_sha256": "not_checked"}}},
    ]}))
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"rank_dedup_manifest": [{"path": str(rank)}]}))
    probes = []

    def probe(path, *, timeout):
        probes.append(path)
        return 4.0

    def unexpected_hash(*_args):
        pytest.fail("legacy clips without a digest do not require a full source read")

    monkeypatch.setattr(export_source, "probe_export_duration", probe)
    monkeypatch.setattr(export_source, "_hash_source", unexpected_hash)
    both_borrowed = threading.Barrier(2, timeout=5)

    def launch(clip_id):
        env = os.environ.copy()
        with export_source.export_child_options(video, inputs, clip_id, "job", "vid", env) as options:
            both_borrowed.wait()
            result = subprocess.run([
                sys.executable, "-c",
                "import sys\nfrom app.pipeline.export_source import inherited_export_source\n"
                "with inherited_export_source(sys.argv[1]) as s: print(s.duration, s.sha256)",
                str(video),
            ], check=True, capture_output=True, env=env, **options)
            return result.stdout.strip()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(launch, ["c1", "c2"])) == [b"4.0 None", b"4.0 None"]
    assert probes == [str(video)]
    video.write_bytes(b"ready to edit")


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_unsupported_filesystem_keeps_independent_stage_verification(tmp_path, monkeypatch):
    from app.pipeline import export_source

    video = tmp_path / "source.mp4"
    video.write_bytes(b"uncached source")
    rank = tmp_path / "rank.json"
    rank.write_text(json.dumps({"clips": [{"clip_id": "x"}]}))
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"rank_dedup_manifest": [{"path": str(rank)}]}))
    monkeypatch.setattr(export_source, "_supports_read_lease", lambda *_: False, raising=False)
    monkeypatch.setattr(export_source, "probe_export_duration", lambda _, **kwargs: 4.0)
    env = {export_source._HANDOFF: "1"}
    with export_source.export_child_options(video, inputs, "x", "job", "vid", env) as options:
        assert options == {}
        assert export_source._HANDOFF not in env


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_abandoned_clip_set_releases_source_after_idle(tmp_path, monkeypatch):
    from app.pipeline import export_source

    video = tmp_path / "source.mp4"
    video.write_bytes(b"source")
    rank = tmp_path / "rank.json"
    rank.write_text('{"clips":[{"clip_id":"done"},{"clip_id":"cancelled"}]}')
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"rank_dedup_manifest": [{"path": str(rank)}]}))
    monkeypatch.setattr(export_source, "probe_export_duration", lambda _, **kwargs: 4.0)
    monkeypatch.setattr(export_source, "_IDLE_SECONDS", 0.1)
    with export_source.export_child_options(video, inputs, "done", "job", "vid", {}) as options:
        assert options
    deadline = time.monotonic() + 3.0
    while True:
        try:
            with video.open("r+b"):
                break
        except PermissionError:
            assert time.monotonic() < deadline, "cancelled clip set left its source locked"
            time.sleep(0.02)


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_stage_time_budget_includes_worker_source_validation(tmp_path, monkeypatch):
    from app.task_engine import adaptive_adapter

    video = tmp_path / "source.mp4"
    video.write_bytes(b"source")
    rank = tmp_path / "rank.json"
    rank.write_text('{"clips":[{"clip_id":"x"}]}')
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"rank_dedup_manifest": [{"path": str(rank)}]}))
    monkeypatch.setattr(adaptive_adapter, "stage_timeout_seconds", lambda _: 0.02)

    def slow_probe(command, **kwargs):
        assert command[0] == "ffprobe", "worker started an export after its time budget"
        assert 0 < kwargs["timeout"] <= 0.02
        time.sleep(0.04)
        return subprocess.CompletedProcess(command, 0, stdout="4.0")

    monkeypatch.setattr(subprocess, "run", slow_probe)
    with pytest.raises(subprocess.TimeoutExpired):
        run_adaptive_stage("gif_clip", video=video, work_dir=tmp_path / "clip",
                           config_snapshot=tmp_path / "config.json", input_manifest=inputs,
                           clip_id="x")
    video.write_bytes(b"timeout released the source")


@pytest.mark.skipif(os.name != "nt", reason="Windows file share modes")
def test_independent_clip_processes_share_one_verified_source(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools are required")
    video = tmp_path / "source.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=32x24:rate=3",
        "-t", "4", "-c:v", "mpeg4", str(video),
    ], check=True)
    digest = hashlib.sha256(video.read_bytes()).hexdigest()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "adaptive": {"gif_max_width": 32, "min_duration": 2},
        "database": {"path": (tmp_path / "library.db").as_posix()},
    }), encoding="utf-8")
    monkeypatch.setenv("GIFAGENT_CONFIG", str(config))
    rank = tmp_path / "rank.json"
    rank.write_text(json.dumps({
        "schema_version": 1, "stage": "rank_dedup", "output_key": "rank_dedup",
        "clip_count": 3, "clips": [
            {"clip_id": clip_id, "start_ts": start, "end_ts": start + 2, "rank": i,
             "guarded_export_window": True,
             "quality_assessment": {"provenance": {"source_file_sha256": expected}}}
            for i, (clip_id, start, expected) in enumerate(
                [("first", 0, digest), ("second", 2, digest), ("bad", 1, "0" * 64)], 1,
            )
        ],
    }), encoding="utf-8")
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"rank_dedup_manifest": [{"path": str(rank)}]}))

    def run(clip_id, work):
        return run_adaptive_stage(
            "gif_clip", video=video, work_dir=tmp_path / work, config_snapshot=config,
            input_manifest=inputs, job_id="job", video_id="video", clip_id=clip_id,
        )

    first = run("first", "one")
    assert first.metrics.get("export_source_identity") == "worker_verified"
    with pytest.raises(PermissionError), video.open("r+b"):
        pass
    second = run("second", "two")
    assert second.metrics["export_source_identity"] == "worker_verified"
    for metric in ("export_source_duration_probes", "export_source_sha256_reads"):
        assert [first.metrics[metric], second.metrics[metric]] == [1, 0]
    assert first.metrics["sha256"] != second.metrics["sha256"]

    with pytest.raises(subprocess.CalledProcessError):
        run("bad", "mismatched-digest")
    assert not list((tmp_path / "mismatched-digest").rglob("*.webp"))

    # After a failed clip, an independent retry must hash the changed bytes
    # even if the source keeps its path, size, inode, and mtime.
    original = video.stat()
    with video.open("r+b") as f:
        f.seek(-1, os.SEEK_END)
        byte = f.read(1)[0]
        f.seek(-1, os.SEEK_END)
        f.write(bytes([byte ^ 1]))
    os.utime(video, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(subprocess.CalledProcessError):
        run("first", "retry")
    assert not list((tmp_path / "retry").rglob("*.webp"))
