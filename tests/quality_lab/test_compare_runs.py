import json
from copy import deepcopy

import pytest

from app.quality_lab import compare_runs as audit
from app.quality_lab.verify_outputs import VideoOutput


def run(tmp_path, job):
    frame = {"timestamp": 2, "caption": "private caption", "path": job + "/frame.jpg"}
    clip = dict(start_ts=1, end_ts=3, best_frame_ts=2, summary="private summary", tags=["a", "b"])
    ranked = dict(clip, clip_id="x", rank=1, final_score=0.75)
    published = dict(clip_id="x", gif_name="x.webp", rank=1, export_sequence=1, start_ts=1, end_ts=3)
    media = {"x.webp": {"sha256": "a" * 64, "size": 1}}
    origin = dict(job=job, source="movie", source_sha256="b" * 64, sampling="timed",
                  ranking="base", result_sha256="c" * 64)
    output = VideoOutput(origin, tmp_path / job, media, {}, [published], [ranked], [clip], {})
    stages = {
        "sample": {"frame_entries": [dict(timestamp=2, artifact_id=job, sha256="abc")], "timestamps": [2]},
        "vlm": {"frames": [frame]}, "refine": {"frames": [deepcopy(frame)]},
        "synthesize": {"scored_frames": [deepcopy(frame)]},
        "rank_dedup": {"clips": [dict(ranked, best_frame=deepcopy(frame))],
                       "action_guard": {"output": 1}, "quality_moe": {"input_count": 1}},
    }
    result = dict(succeeded=[dict(published, formal_path=job + "/x.webp")],
                  gif_clip_terminal_statuses=[dict(clip_id="x", stage_id=job)])
    return audit.Run(output, stages, result, None)


def test_anchor_matching_uses_branch_and_multiplicity_not_positions():
    a = dict(sampling_arm="A", start_ts=1, end_ts=2, best_frame_ts=1, summary="one", tags=["a", "b"])
    b = dict(a, summary="two")
    c = dict(a, sampling_arm="B")
    compared = audit._match([a, b, c], [b, dict(a, tags=["b", "a"]), a],
                            audit.ANCHOR, "summary", "tags", "record")
    assert compared == dict(baseline=3, candidate=3, common=2, same_order=False,
                            summary_changed=0, tags_changed=0, record_changed=0)
    # A changed tag order on the only matching copy counts.
    assert audit._match([a], [dict(a, tags=["b", "a"])], audit.ANCHOR, "tags")["tags_changed"] == 1
    assert audit._match([a, b], [a, a], audit.ANCHOR, "summary")["summary_changed"] == 1


def test_frame_alignment_and_earliest_change(tmp_path):
    old, new = run(tmp_path, "old"), run(tmp_path, "new")
    assert audit.compare(old, new)["first_observed_difference"] is None
    new.stages["vlm"]["frames"].insert(0, {"timestamp": 1})
    new.output.synthesized[0]["summary"] = "updated"
    report = audit.compare(old, new)
    assert report["first_observed_difference"] == "vlm"
    assert report["vlm"] == dict(baseline=1, candidate=2, common=1, same_order=False,
                                 record_changed=0, same_arms=True)
    assert report["synthesize"]["summary_changed"] == 1
    new.stages["sample"]["sampling_arms"] = {"A": [2]}
    assert audit.compare(old, new)["first_observed_difference"] == "sample"
    new.stages["sample"]["frame_entries"][0]["sha256"] = "other"
    assert audit.compare(old, new)["sample"]["record_changed"] == 1


def test_midpoint_analysis_and_metadata_never_override_strict_evidence(tmp_path):
    old, new = run(tmp_path, "old"), run(tmp_path, "new")
    for r in (old, new):
        r.stages["synthesize"]["scored_frames"] = [{"timestamp": 1}]
    new.stages["rank_dedup"]["clips"][0]["best_frame"]["caption"] = "changed"
    new.output.origin["result_sha256"] = "d" * 64
    new.output.synthesized[0]["tags"].reverse()
    report = audit.compare(old, new)
    assert report["first_observed_difference"] == "synthesize"
    assert report["synthesize"]["tags_changed"] == 1
    assert "result_file" in report["strict_differences"]
    assert "synthesis_text" in report["strict_differences"]
    assert report["exports"]["changed_fields_on_common_clips"] == {"formal_path": 1}
    assert report["exports"]["changed_terminal_fields"] == {"stage_id": 1}
    assert report["rank_dedup"]["midpoint_embedding_text_changed"] == 1
    assert report["rank_dedup"]["common_new_midpoint"] == 1
    assert "private" not in json.dumps(report)


@pytest.mark.parametrize("change", ["best_frame", "action", "quality"])
def test_rank_details_are_observable_without_changing_strict_acceptance(tmp_path, change):
    old, new = run(tmp_path, "a"), run(tmp_path, "b")
    rank = new.stages["rank_dedup"]
    if change == "best_frame":
        rank["clips"][0]["best_frame"]["caption"] = "updated"
    elif change == "action":
        rank["action_guard"]["output"] = 3
    else:
        rank["quality_moe"]["input_count"] = 2
    report = audit.compare(old, new)
    assert report["first_observed_difference"] == "rank_dedup"
    assert report["strict_differences"] == []
    new.output.origin["result_sha256"] = "d" * 64
    assert audit.compare(old, new)["first_observed_difference"] == "rank_dedup"


def test_media_comparison_respects_renames_and_duplicate_hashes(tmp_path):
    old, new = run(tmp_path, "old"), run(tmp_path, "new")
    old.output.media["y.webp"] = old.output.media["x.webp"]
    new.output.media["z.webp"] = new.output.media.pop("x.webp")
    new.output.order[0]["gif_name"] = "z.webp"
    result = audit.compare(old, new)["exports"]
    assert result["same_bytes"] == 1
    assert result["same_name_and_bytes"] == 0


def test_match_exports_independent_of_id_and_filename(tmp_path):
    old, new = run(tmp_path, "a"), run(tmp_path, "b")
    new.output.media["two.webp"] = new.output.media.pop("x.webp")
    new.output.order[0].update(clip_id="y", gif_name="two.webp", rank=2)
    new.output.ranked[0].update(clip_id="y", rank=2, final_score=0.99)
    result = audit.compare(old, new)
    assert result["exports"]["same_window_and_bytes"] == {
        "common": 1, "unique_pairs": 1, "ambiguous": 0,
        "id_changed": 1, "rank_changed": 1, "score_changed": 1,
    }
    assert result["strict_differences"]
    new.output.order[0]["end_ts"] = 3.00001
    assert audit._same_exports(old.output, new.output)["common"] == 0


def test_do_not_guess_ranks_for_repeated_window_and_bytes(tmp_path):
    old, new = run(tmp_path, "a"), run(tmp_path, "b")
    old.output.media["two.webp"] = old.output.media["x.webp"]
    old.output.order.append(dict(old.output.order[0], gif_name="two.webp", clip_id="y", rank=2))
    old.output.ranked.append(dict(old.output.ranked[0], clip_id="y", rank=2))
    new.output.ranked[0].update(rank=3, final_score=0.5)
    assert audit._same_exports(old.output, new.output) == {
        "common": 1, "unique_pairs": 0, "ambiguous": 1,
        "id_changed": 0, "rank_changed": 0, "score_changed": 0,
    }


def _entry(peak, score, decision, **attrs):
    row = dict(start_ts=peak - 1, end_ts=peak + 1, peak_ts=peak, score=score, decision=decision,
               keeper_index=None, similarity=None, gap_s=None, quality_index=None)
    row.update(attrs)
    return row


def _trace(run, *rows, mode="timed"):
    run.output.origin["sampling"] = mode
    rank = run.stages["rank_dedup"]
    rank["dedup_trace"] = dict(schema_version=1, mode=mode, rows=list(rows))
    rank["quality_moe"]["input_count"] = sum(x["decision"] == "kept" for x in rows)


def test_trace_follows_same_window_across_reordered_keepers_and_suppression_chain(tmp_path):
    a, b = run(tmp_path, "a"), run(tmp_path, "b")
    _trace(a, _entry(1, .7, "embedding", keeper_index=1, similarity=.93, gap_s=4),
           _entry(5, .8, "temporal", keeper_index=2, gap_s=5),
           _entry(10, .9, "kept", quality_index=0))
    only_one = audit.compare(a, b)["rank_dedup"]["dedup_trace"]
    assert only_one == {"baseline": {"kept": 1, "temporal": 1, "embedding": 1}, "candidate": None}
    _trace(b, _entry(10, .9, "kept", quality_index=0),
           _entry(1, .65, "temporal", keeper_index=0, gap_s=9),
           _entry(5, .8, "temporal", keeper_index=0, gap_s=5))
    report = audit.compare(a, b)
    assert report["first_observed_difference"] == "rank_dedup"
    assert report["strict_differences"] == []
    trace = report["rank_dedup"]["dedup_trace"]
    assert trace["score_changed"] == trace["keeper_window_changed"] == 1
    assert trace["unique_pairs"] == 3 and trace["ambiguous"] == 0
    assert trace["decision_changes"] == {"embedding->temporal": 1}
    assert "private" not in json.dumps(report)


def test_trace_preserves_multiplicity_for_union_ties_and_short_windows(tmp_path):
    a, b = run(tmp_path, "a"), run(tmp_path, "b")
    for r in (a, b):
        _trace(r, _entry(1, .7, "same_window", keeper_index=1),
               _entry(1, .9, "kept", quality_index=0),
               _entry(1, .9, "same_window", keeper_index=1),
               _entry(8, None, "short_window"), mode="lighthouse_union")
    trace = audit.compare(a, b)["rank_dedup"]["dedup_trace"]
    assert trace["identical"] and trace["common"] == 4
    assert trace["unique_pairs"] == 1 and trace["ambiguous"] == 3
    assert not trace["decision_changes"]
    b.stages["rank_dedup"]["dedup_trace"]["rows"][0]["score"] = .9
    with pytest.raises(ValueError, match="same_window order"):
        audit.compare(a, b)


@pytest.mark.parametrize("defect", [
    {"keeper_index": 1}, {"keeper_index": -1}, {"keeper_index": True}, {"gap_s": 4.5},
    {"quality_index": 0}, {"score": float("nan")}, {"score": 1}, {"decision": "same_window"},
    {"start_ts": 15}, {"peak_ts": False}, {"similarity": .99},
])
def test_reject_inconsistent_dedup_telemetry(tmp_path, defect):
    a, b = run(tmp_path, "a"), run(tmp_path, "b")
    row = _entry(5, .8, "temporal", keeper_index=0, gap_s=3)
    row.update(defect)
    _trace(a, _entry(2, .9, "kept", quality_index=0), row)
    with pytest.raises(ValueError, match="Invalid dedup trace"):
        audit.compare(a, b)


def test_disallow_self_comparison_and_wrong_source(tmp_path):
    old, new = run(tmp_path, "old"), run(tmp_path, "new")
    with pytest.raises(ValueError, match="Independent jobs"):
        audit.compare(old, old)
    shared = run(tmp_path, "old")
    shared.output.origin["job"] = "other"
    with pytest.raises(ValueError, match="Independent export directories"):
        audit.compare(old, shared)
    new.output.origin["source_sha256"] = "e" * 64
    with pytest.raises(ValueError, match="source_sha256"):
        audit.compare(old, new)


def test_missing_or_ambiguous_log_is_not_evidence(tmp_path):
    log = tmp_path / "stage.log"
    assert audit._embedding_counts(log) is None
    line = "  Embedding dedup: 10 -> 4 clips\n"
    log.write_text(line)
    assert audit._embedding_counts(log) == [10, 4]
    log.write_text(line * 2)
    assert audit._embedding_counts(log) is None


def test_experiment_selects_job_and_pin_and_rejects_unknown_filters(tmp_path, monkeypatch):
    (tmp_path / "input-digests.json").write_text(json.dumps({
        "run_root": str(tmp_path), "files": [{"id": "v1"}, {"id": "v2"}],
    }))
    (tmp_path / "baseline-pins.json").write_text(json.dumps({
        "timed": {"db": "old.db", "job_id": "old", "result_sha256": {"v2": "pinned"}},
    }))
    cell = tmp_path / "candidate_timed"
    cell.mkdir()
    (cell / "run.json").write_text('{"job_id":"new"}')
    calls = []

    def fake_read(db, job, source, mode, pin=None):
        calls.append((job, source["id"], pin))
        return run(tmp_path, job)

    monkeypatch.setattr(audit, "read_run", fake_read)
    assert set(audit.audit(tmp_path, "timed", "v2")["timed"]) == {"v2"}
    assert calls == [("old", "v2", "pinned"), ("new", "v2", None)]
    for mode, video in (("unknown", None), ("timed", "bad")):
        with pytest.raises(ValueError):
            audit.audit(tmp_path, mode, video)
