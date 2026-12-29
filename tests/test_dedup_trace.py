"""Offline checks of the optional rank-stage decision trace."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.pipeline.config import extract_config
from app.pipeline.direct import _lineage_manifest_ref
from app.pipeline.stage_io import _save_manifest
from app.pipeline.stages import rank_dedup as stage
from app.services.export_ranking import adult_moe_export_score


def _clip(peak, score, **kw):
    return {
        "start_ts": peak - 2, "end_ts": peak + 2, "best_frame_ts": peak,
        "best_frame": {"timestamp": peak, "caption": "sensitive caption", "path": "private/file"},
        "gif_worthiness": score, "frame_count": 1, "guarded_export_window": True,
        "summary": "sensitive summary", **kw,
    }


@pytest.fixture
def run_stage(tmp_path, monkeypatch):
    monkeypatch.setattr(stage, "_rank_video_duration", lambda _: 180.0)
    monkeypatch.setattr(stage, "_apply_boundary_snaps", lambda *_: {})
    monkeypatch.setattr(stage, "materialize_action_candidates", lambda **kw: SimpleNamespace(
        clips=[kw["clip"]], action_metrics={"input": 1, "output": 1}, transition_metrics={},
    ))

    def run(clips, *, union=False, vectors=None, enabled=True, **settings):
        mode = "lighthouse_union" if union else "timed"
        cfg = extract_config({
            "adaptive": {
                "sampling_mode": mode, "dedup_trace_enabled": enabled,
                "min_duration": 4, "max_duration": 10,
                "embedding_dedup_threshold": 0.9, "embedding_dedup_max_gap_s": 15,
                "temporal_dedup_min_gap_s": 5, **settings,
            },
            "quality_moe": {"enabled": False},
        })
        synth = {"stage": "synthesize", "schema_version": 1, "clips": clips, "scored_frames": []}
        if union:
            synth["sampling_arms"] = {"A": [], "B": []}
        path = _save_manifest(str(tmp_path), "synthesize", synth)
        inputs = {"synthesize_manifest": [_lineage_manifest_ref(path, "synthesize_manifest")]}

        def compute(items):
            assert vectors is not None and len(items) == len(vectors)
            return vectors

        monkeypatch.setattr(stage, "_compute_clip_embeddings", compute)
        result = stage._stage_rank_dedup("private/movie.mp4", str(tmp_path), str(tmp_path), cfg, inputs)
        assert [a["artifact_kind"] for a in result["_artifacts"]] == [
            "rank_dedup_manifest", "rank_candidate_ledger",
        ]
        assert "dedup_trace" not in result
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "rank_candidate_ledger_manifest.json", "rank_dedup_manifest.json", "synthesize_manifest.json",
        ]
        payload = json.loads(Path(result["_artifacts"][0]["path"]).read_bytes())
        payload.pop("timings", None)
        return payload
    return run


def _with_parity(run_stage, clips, **kwargs):
    original = run_stage(clips, enabled=False, **kwargs)
    assert "dedup_trace" not in original
    current = run_stage(clips, **kwargs)
    trace = current.pop("dedup_trace")
    assert current == original
    assert set(trace) == {"schema_version", "mode", "rows"}
    assert trace["schema_version"] == 1
    assert len(trace["rows"]) == len(clips)
    assert current["quality_moe"]["input_count"] == sum(r["decision"] == "kept" for r in trace["rows"])
    for row in trace["rows"]:
        assert set(row) == {"start_ts", "end_ts", "peak_ts", "score", "decision", "keeper_index",
                            "similarity", "gap_s", "quality_index"}
        assert all(v is None or type(v) in (int, float) for k, v in row.items() if k != "decision")
    assert "private" not in json.dumps(trace) and "sensitive" not in json.dumps(trace)
    return trace


@pytest.mark.parametrize("value", [False, None, "true", "false", 1, 1.0, [], {}])
def test_trace_requires_explicit_boolean_true(run_stage, value):
    assert extract_config({})["dedup_trace_enabled"] is False
    assert extract_config({"adaptive": {"dedup_trace_enabled": value}})["dedup_trace_enabled"] is False
    assert "dedup_trace" not in run_stage([], enabled=value)


@pytest.mark.parametrize("union", [True, False])
def test_empty_input_keeps_a_typed_empty_trace(run_stage, union):
    trace = _with_parity(run_stage, [], union=union)
    assert trace == {"schema_version": 1, "mode": "lighthouse_union" if union else "timed", "rows": []}


def test_timed_tracks_immediate_keeper_even_if_it_loses_later(run_stage):
    clips = [_clip(19, 0.3), _clip(15, 0.4, final_score=0.8), _clip(10, 0.9),
             _clip(55, 0.7), _clip(22, 0.2)]
    vectors = [[1, 0.25], [1, 0], [0, 1], [float("nan")], [1, 0]]
    trace = _with_parity(run_stage, clips, vectors=vectors, max_output=1)
    assert trace["mode"] == "timed"
    a, b, c, d, e = trace["rows"]
    assert [r["decision"] for r in trace["rows"]] == ["embedding", "temporal", "kept", "kept", "embedding"]
    assert a["keeper_index"] == e["keeper_index"] == 1 and b["keeper_index"] == 2
    assert a["similarity"] == pytest.approx(1 / (1 + 0.25**2)**0.5)
    assert e["similarity"] == pytest.approx(1.0)
    assert (a["gap_s"], b["gap_s"], e["gap_s"]) == (4, 5, 7)
    assert b["similarity"] is None and b["score"] == 0.8
    assert (c["quality_index"], d["quality_index"]) == (0, 1)
    assert all(row["quality_index"] is None for row in (a, b, e))
    assert d["keeper_index"] is d["gap_s"] is d["similarity"] is None


def test_no_dedup_preserves_pre_rank_positions_and_midpoint_fallback(run_stage):
    clips = [_clip(9, 0.3, best_frame={}), _clip(10, 0.8)]
    trace = _with_parity(run_stage, clips, embedding_dedup_enabled=False, temporal_dedup_enabled=False)
    assert [(r["peak_ts"], r["quality_index"]) for r in trace["rows"]] == [(9, 0), (10, 1)]


def test_union_uses_resolved_windows_and_exact_scorer_with_ties_and_replacement(run_stage):
    clips = [
        _clip(10, 0.8, sampling_arm="A"),
        _clip(10, 0.8, sampling_arm="B"),
        _clip(60, 0.8, sampling_arm="A"),
        _clip(10.0000001, 0.4, sampling_arm="B"),
        _clip(90, 0.5, sampling_arm="B", guarded_export_window=False, frame_count=2,
              start_ts=89.8, end_ts=90.2),
    ]
    clips[3]["best_frame"]["sex_act"] = 0.95
    trace = _with_parity(run_stage, clips, union=True, score_prompt_mode="adult")
    assert trace["mode"] == "lighthouse_union"
    a, b, c, d, e = trace["rows"]
    assert [r["decision"] for r in trace["rows"]] == ["same_window", "same_window", "kept", "kept", "short_window"]
    assert a["keeper_index"] == 3 and b["keeper_index"] == 0
    assert d["score"] == adult_moe_export_score(clips[3])["final_score"] > a["score"]
    assert d["start_ts"] == clips[3]["start_ts"] != a["start_ts"]
    assert d["quality_index"] == 0 and c["quality_index"] == 1
    assert e["score"] is e["quality_index"] is e["keeper_index"] is None
    assert e["end_ts"] - e["start_ts"] == pytest.approx(3.4)
    assert all(row["similarity"] is row["gap_s"] is None for row in trace["rows"])
