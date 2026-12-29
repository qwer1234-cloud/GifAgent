import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.pipeline import direct
from app.pipeline.config import extract_config
from app.pipeline.stage_io import _load_manifest, _save_manifest
from app.pipeline.stages import discover, gif_clip, rank_dedup, refine, sample, synthesize, vlm
from app.pipeline.vlm_runtime import VlmRuntimeConfig
from app.services import lighthouse


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.touch()
    frames = tmp_path / "frames"
    exports = tmp_path / "exports"
    work = tmp_path / "work"
    for folder in (frames, exports, work):
        folder.mkdir()
    snapshot = {
        "adaptive": {
            "sampling_mode": "lighthouse_union", "sample_interval": 20,
            "refine_radius": 2, "refine_interval": 2, "refine_threshold": 0.85,
            "merge_gap": 12, "min_duration": 2, "max_duration": 8,
            "worthiness_threshold": 0.5, "action_guard_enabled": False,
            "transition_guard_enabled": False, "potplayer_pbf_enabled": False,
            "temporal_dedup_enabled": True, "temporal_dedup_min_gap_s": 120,
        },
        "preference_memory": {"enabled": False},
        "quality_moe": {"enabled": False},
    }
    calls = {"coarse": [], "refine": [], "evidence": [], "exports": [], "worker": []}
    proposals = [{"start_s": 31, "end_s": 32.5, "score": 0.9}]

    def predict(*args):
        calls["worker"].append(args)
        return proposals

    # Mock external processes and model responses while using real pipeline manifests.
    monkeypatch.setattr("app.services.lighthouse._official_predictions", predict)
    monkeypatch.setattr(discover.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout="120", stderr="", returncode=0,
    ))

    def extract(_video, timestamps, directory, **kwargs):
        for ts in timestamps:
            path = Path(directory) / f"frame-{ts}.jpg"
            Image.new("RGB", (128, 128), "white").save(path)
            yield SimpleNamespace(timestamp_s=ts, path=str(path), ok=True)

    monkeypatch.setattr(sample, "extract_frames", extract)
    monkeypatch.setattr(refine, "extract_frames", extract)

    def score(pass_name, **kw):
        ts = kw["timestamp"]
        calls[pass_name].append(ts)
        scores = {20: 0.7, 30: 0.94, 31.75: 0.95, 40: 0.7, 100: 0.8,
                  32: 0.7, 33.75: 0.7}
        return {
            "timestamp": ts, "path": kw["frame_path"], "gif_worthiness": scores.get(ts, 0.1),
            "caption": "fixture", "emotional_core": "joy",
        }, None

    monkeypatch.setattr(vlm, "_score_vlm_frame", lambda **kw: score("coarse", **kw))
    monkeypatch.setattr(refine, "_score_vlm_frame", lambda **kw: score("refine", **kw))
    materialize = rank_dedup.materialize_action_candidates

    def record_evidence(**kw):
        calls["evidence"].append({f["timestamp"] for f in kw["scored_frames"]})
        return materialize(**kw)

    monkeypatch.setattr(rank_dedup, "materialize_action_candidates", record_evidence)
    monkeypatch.setattr(rank_dedup, "_compute_clip_embeddings", lambda clips: [[1, 0]] * len(clips))
    monkeypatch.setattr(direct, "_video_level_synthesis", lambda _: {})

    def export(**kw):
        calls["exports"].append(kw)
        Path(kw["output_path"]).write_bytes(b"fixture animation")
        return SimpleNamespace(success=True, size_bytes=17, error=None)

    monkeypatch.setattr(gif_clip, "run_webp_export_attempt", export)
    return SimpleNamespace(video=str(video), frames=str(frames), work=str(work),
                           exports=str(exports), cfg=extract_config(snapshot), calls=calls)


def _inputs(result):
    refs = {}
    for artifact in result["_artifacts"]:
        kind = artifact["artifact_kind"]
        refs.setdefault(kind, []).append(direct._lineage_manifest_ref(artifact["path"], kind))
    return refs


def _run_sample(pipeline):
    p = pipeline
    discovered = _inputs(discover._stage_discover(p.video, p.work, p.cfg))
    sampled = _inputs(sample._stage_sample(p.video, p.frames, p.work, p.cfg, discovered))
    sampled["sample_frames"] = _load_manifest(p.work, "sample")["frame_entries"]
    return discovered, sampled


def test_staged_union_preserves_overlapping_windows_and_arm_local_evidence(pipeline):
    p = pipeline
    discovered, sampled = _run_sample(p)
    assert _load_manifest(p.work, "sample")["timestamps"] == [
        10, 20, 30, 31.75, 40, 50, 60, 70, 80, 90, 100, 110,
    ]
    runtime = {"vlm": {"model": "fixture", "base_url": "http://fixture.invalid"}}
    scored = _inputs(vlm._stage_vlm(p.frames, p.work, p.cfg, sampled, runtime))
    assert p.calls["coarse"] == [10, 20, 30, 31.75, 40, 50, 60, 70, 80, 90, 100, 110]
    refined = _inputs(refine._stage_refine(p.video, p.frames, p.work, p.cfg, {
        **discovered, **scored,
    }, runtime))
    assert p.calls["refine"] == [28, 29.75, 32, 33.75]
    merged = _inputs(synthesize._stage_synthesize(p.work, p.cfg, refined, clip_llm=False))
    ranked = _inputs(rank_dedup._stage_rank_dedup(
        p.video, p.exports, p.work, p.cfg, merged, {"_stage_id": "direct"},
    ))
    assert p.calls["evidence"] == [
        {20, 30, 32, 40, 100}, {20, 30, 32, 40, 100},
        {20, 31.75, 33.75, 40, 100}, {20, 31.75, 33.75, 40, 100},
    ]
    clips = _load_manifest(p.work, "rank_dedup")["clips"]
    assert [c["best_frame_ts"] for c in clips] == [31.75, 30, 100]
    for clip in clips:
        gif_clip._stage_gif_clip(p.video, p.frames, p.exports, p.work, p.cfg,
                                  clip_id=clip["clip_id"], inputs={**merged, **ranked})
        manifest = _load_manifest(p.work, f"gif_clip_{clip['clip_id']}")
        if clip["best_frame_ts"] == 31.75:
            assert manifest["start_ts"] == pytest.approx(28.55)
            assert manifest["end_ts"] == pytest.approx(36.55)
        elif clip["best_frame_ts"] == 30:
            assert manifest["start_ts"] == pytest.approx(26.8)
            assert manifest["end_ts"] == pytest.approx(34.8)


def test_timed_keeps_full_grid_without_worker(pipeline):
    p = pipeline
    p.cfg.pop("sampling_mode", None)
    _save_manifest(p.work, "discover", {
        "schema_version": 1, "stage": "discover", "duration_s": 640, "video_path": p.video,
    })
    path = Path(p.work) / "discover_manifest.json"
    sample._stage_sample(p.video, p.frames, p.work, p.cfg, {
        "discover_manifest": [direct._lineage_manifest_ref(str(path), "discover_manifest")],
    })
    assert _load_manifest(p.work, "sample")["timestamps"] == list(range(20, 640, 20))
    assert p.calls["worker"] == []


def test_union_propagates_worker_failure(pipeline, monkeypatch):
    def fail(*_args):
        raise RuntimeError("Lighthouse inference failed")

    monkeypatch.setattr("app.services.lighthouse._official_predictions", fail)
    with pytest.raises(RuntimeError, match="Lighthouse inference failed"):
        _run_sample(pipeline)


def test_union_uses_the_same_proposals_as_the_reviewed_lighthouse_arm(tmp_path, monkeypatch):
    from app.quality_lab.lighthouse_engine import _sample_arms
    from app.services import lighthouse

    proposals = [
        {"start_s": 40, "end_s": 50, "score": 0.9},
        {"start_s": 41, "end_s": 51, "score": 0.8},
        {"start_s": 123, "end_s": 127, "score": 0.7},
    ]
    monkeypatch.setattr(lighthouse, "_official_predictions", lambda *args: proposals)
    production = lighthouse.sample_lighthouse_union(
        "test.mp4", 180, list(range(7, 180, 7)), str(tmp_path),
    )
    _, reviewed, metadata = _sample_arms(180, 7, 24, proposals, 6)
    assert metadata["extra_b_times"] == [45, 125]
    assert production["B"] == reviewed
    assert len(production["A"]) == 30


def test_video_shorter_than_an_export_window_does_not_launch_lighthouse(pipeline):
    assert lighthouse.sample_lighthouse_union(pipeline.video, 1.5, [], pipeline.work) == {"A": [], "B": []}
    assert not pipeline.calls["worker"]


def test_union_caps_baseline_and_keeps_highest_valid_proposal_midpoints(pipeline, monkeypatch):
    p = pipeline
    monkeypatch.setattr(lighthouse, "_official_predictions", lambda *_: [
        {"start_s": 19, "end_s": 21, "score": 99},  # shared baseline at 20
        {"start_s": 1, "end_s": 3, "score": "nan"},
        {"start_s": 8, "end_s": 6, "score": 98},
        *({"start_s": 13.95 + n / 4, "end_s": 14.05 + n / 4, "score": n} for n in range(8)),
    ])
    arms = lighthouse.sample_lighthouse_union(p.video, 800, range(20, 800, 20), p.work)
    baseline = set(arms["A"]) & set(arms["B"])
    assert len(baseline) == 24
    assert min(baseline) == 20 and max(baseline) == 780
    assert len(set(arms["A"]) - baseline) == 6
    assert sorted(set(arms["B"]) - baseline) == [14.5, 14.75, 15, 15.25, 15.5, 15.75]


def test_union_fails_on_coarse_model_error(pipeline, monkeypatch):
    p = pipeline
    _, sampled = _run_sample(p)
    score = vlm._score_vlm_frame

    def partial_failure(**kw):
        return (None, "fixture model error") if kw["timestamp"] == 31.75 else score(**kw)

    monkeypatch.setattr(vlm, "_score_vlm_frame", partial_failure)
    runtime = {"vlm": {"model": "fixture", "base_url": "http://fixture.invalid"}}
    with pytest.raises(RuntimeError, match="31.75s: fixture model error"):
        vlm._stage_vlm(p.frames, p.work, p.cfg, sampled, runtime)


def test_frozen_lighthouse_uses_external_python_and_bundled_worker(tmp_path, monkeypatch, capsys):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    worker = scripts / "lighthouse_worker.py"
    worker.write_text(
        "import sys\nfrom pathlib import Path\n"
        "print('Lighthouse cache {\"proposal_hit\": true}')\n"
        "output = Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "output.write_text('[{\"start_s\": 1, \"end_s\": 2, \"score\": 1}]')\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    weights = tmp_path / "weights"
    weights.touch()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setenv("LIGHTHOUSE_PYTHON", sys.executable)
    monkeypatch.setenv("LIGHTHOUSE_CHECKPOINT", str(weights))
    monkeypatch.setenv("LIGHTHOUSE_SLOWFAST", str(weights))
    assert lighthouse._official_predictions(tmp_path / "fixture.mp4", "action", 3, work) == [
        {"start_s": 1, "end_s": 2, "score": 1},
    ]
    assert not list(work.iterdir())
    assert 'Lighthouse cache {"proposal_hit": true}' in capsys.readouterr().out


def test_direct_union_checkpoint_resumes_both_arms(pipeline):
    p = pipeline
    runtime = VlmRuntimeConfig(
        provider="ollama", model="fixture", base_url="http://fixture.invalid",
        manage_lifecycle=False, launch_mode="none", retry_delay_s=0.0,
    )

    def run():
        result = direct.run_pipeline(p.video, p.frames, p.exports, p.cfg, runtime)
        return [(r["start_ts"], r["end_ts"]) for r in result["gif_exports"]]

    first = run()
    assert len(first) == 3
    assert run() == first
    assert len(p.calls["worker"]) == 1
    assert p.calls["coarse"].count(31.75) == 1
    assert p.calls["refine"].count(33.75) == 1

    p.cfg["sampling_mode"] = "timed"
    assert run() != first
    assert p.calls["coarse"][-5:] == [20, 40, 60, 80, 100]

    p.cfg["sampling_mode"] = "lighthouse_union"
    assert run() == first
    assert len(p.calls["worker"]) == 1
