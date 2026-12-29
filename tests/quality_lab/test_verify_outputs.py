import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from app.quality_lab.verify_outputs import VideoOutput, publish_comparison
from app.quality_lab import verify_outputs
from app.task_engine.fingerprints import canonical_hash, fingerprint_video, sha256_file


def film(directory: Path, job: str) -> VideoOutput:
    directory.mkdir()
    media, order, ranked, library = {}, [], [], {}
    for i, cid in enumerate(("a", "b"), 1):
        name = f"{cid}.webp"
        content = cid.encode()
        (directory / name).write_bytes(content)
        media[name] = {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
        order.append(dict(clip_id=cid, gif_name=name, rank=i, export_sequence=i))
        ranked.append(dict(clip_id=cid, rank=i, export_sequence=i, summary=cid, tags=[cid]))
        library[cid] = dict(vlm_summary={"summary": cid}, tags=["one", "two"])
    sidecars = {}
    for name in ("film.pbf", "film_result.json"):
        (directory / name).write_bytes(name.encode())
        sidecars[name] = hashlib.sha256(name.encode()).hexdigest()
    origin = dict(job=job, source="film", source_sha256="1" * 64, sampling="timed",
                  ranking="base", result_sha256=sidecars["film_result.json"])
    return VideoOutput(origin, directory, media, sidecars, order, ranked, deepcopy(ranked), library)


def test_matching_candidate_is_published_and_idempotent(tmp_path):
    ref = film(tmp_path / "old", "first")
    new = film(tmp_path / "new", "second")
    dest = tmp_path / "accepted"
    first = publish_comparison(ref, new, dest)
    assert first["selected"] == "candidate"
    assert publish_comparison(ref, new, dest) == first
    (dest / "exports/a.webp").write_bytes(b"x")
    with pytest.raises(ValueError, match="SHA-256"):
        publish_comparison(ref, new, dest)


@pytest.mark.parametrize("change", ["bytes", "file_set", "order", "rank", "summary", "tags", "pbf", "result"])
def test_each_difference_publishes_the_entire_original_video(tmp_path, change):
    ref = film(tmp_path / "old", "first")
    new = film(tmp_path / "new", "second")
    if change == "bytes":
        (new.directory / "a.webp").write_bytes(b"x")
        new.media["a.webp"]["sha256"] = hashlib.sha256(b"x").hexdigest()
    elif change == "file_set":
        del new.media["b.webp"]
    elif change == "order":
        new.order.reverse()
    elif change == "rank":
        new.ranked[0]["rank"] = 2
    elif change == "summary":
        new.synthesized[0]["summary"] += " "
    elif change == "tags":
        new.library["a"]["tags"].reverse()
    else:
        name = "film.pbf" if change == "pbf" else "film_result.json"
        new.sidecars[name] = hashlib.sha256(b"x").hexdigest()
        if change == "result":
            new.origin["result_sha256"] = new.sidecars[name]
    dest = tmp_path / "accepted"
    receipt = publish_comparison(ref, new, dest)
    assert receipt["selected"] == "baseline" and receipt["differences"]
    assert json.loads((dest / "index.json").read_bytes()) == ref.index()
    assert {p.name: p.read_bytes() for p in (dest / "exports").iterdir()} == {
        p.name: p.read_bytes() for p in ref.directory.iterdir()
    }


def test_invalid_candidate_falls_back_but_damaged_baseline_cannot_publish(tmp_path):
    ref = film(tmp_path / "old", "first")
    evidence = dict(candidate_error="damaged candidate", candidate_job="second")
    assert publish_comparison(ref, None, tmp_path / "good", **evidence)["selected"] == "baseline"
    (ref.directory / "a.webp").write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        publish_comparison(ref, None, tmp_path / "bad", **evidence)
    assert not (tmp_path / "bad").exists()


def test_candidate_changed_between_comparison_and_copy_falls_back(tmp_path):
    ref = film(tmp_path / "old", "first")
    new = film(tmp_path / "new", "second")
    (new.directory / "b.webp").write_bytes(b"changed in flight")
    dest = tmp_path / "accepted"
    receipt = publish_comparison(ref, new, dest)
    assert receipt["selected"] == "baseline" and receipt["differences"] == ["candidate_integrity"]
    assert (dest / "exports/b.webp").read_bytes() == b"b"


def test_wrong_baseline_or_unfinished_candidate_cannot_publish(tmp_path, monkeypatch):
    ref = film(tmp_path / "old", "first")
    source = tmp_path / "film.mp4"
    source.write_bytes(b"source")
    database = tmp_path / "candidate.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE task_videos(job_id, path, status)")
        conn.execute("INSERT INTO task_videos VALUES ('second', ?, 'running')", (str(source),))
    monkeypatch.setattr(verify_outputs, "load_video", lambda *args, **kwargs: ref)
    options = dict(source=source, source_sha256=hashlib.sha256(b"source").hexdigest(),
                   baseline_job="first", candidate_job="second", baseline_db=database, candidate_db=database,
                   baseline_result_sha256=ref.origin["result_sha256"], mode="timed", output=tmp_path / "accepted")
    with pytest.raises(ValueError, match="Baseline files, order or summaries changed"):
        verify_outputs.verify_and_publish(**options, baseline_index_sha256="0" * 64)
    with pytest.raises(ValueError, match="has not reached a terminal state"):
        verify_outputs.verify_and_publish(**options, baseline_index_sha256=canonical_hash(ref.index()))
    assert not options["output"].exists()


def _comparison(tmp_path, *, malformed_job=None, bad_clips=None, shared_exports=False):
    """Use real committed snapshots and registered v1 artifacts, including their hashes."""
    source = tmp_path / "film.mp4"
    source.write_bytes(b"source")
    source_sha = sha256_file(source)
    options = dict(source=source, source_sha256=source_sha, mode="timed", output=tmp_path / "accepted")
    for job in ("baseline", "candidate"):
        root = tmp_path / job
        root.mkdir()
        folder = tmp_path / ("shared" if shared_exports else job) / "exports"
        folder.mkdir(parents=True, exist_ok=True)
        media = folder / "clip.webp"
        media.write_bytes(b"fixture")
        clip = dict(clip_id="a", rank=1, export_sequence=1, start_ts=1, end_ts=3)
        exported = dict(**clip, formal_path=str(media), gif_name=media.name,
                        size_bytes=media.stat().st_size, sha256=sha256_file(media))
        result = dict(schema_version=1, stage="materialize", video_path=str(source),
                      formal_export_dir=str(folder), ranking_mode="base", gif_count=1,
                      succeeded=[exported], failed=[], cancelled=[])
        manifest = json.dumps(dict(schema_version=1, stage="materialize", gif_count=1,
                                   failed_count=0, cancelled_count=0)).encode()
        artifacts = {
            "synthesize_manifest": dict(schema_version=1, stage="synthesize",
                                        clips=bad_clips if malformed_job == job else [clip]),
            "rank_dedup_manifest": dict(schema_version=1, stage="rank_dedup", clip_count=1, clips=[clip]),
            "gif_clip_manifest": dict(schema_version=1, stage="gif_clip", clip_id="a", gif_path=str(media),
                                      sha256=sha256_file(media), parent_source={"source_file_sha256": source_sha},
                                      library_text={"vlm_summary": {}, "tags": []}),
            "result": result,
        }
        config = dict(export_base_dir=str(folder.parent), adaptive=dict(
            sampling_mode="timed", potplayer_pbf_enabled=False, library_ingest_enabled=False,
        ))
        db = root / "tasks.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE task_jobs(job_id,config_json);
                CREATE TABLE task_videos(job_id,video_id,fingerprint,path,status);
                CREATE TABLE task_stages(stage_id,stage_name,video_id,status,result_generation);
                CREATE TABLE task_artifacts(job_id,video_id,stage_id,artifact_kind,path,sha256,size_bytes,clip_id);
                CREATE TABLE task_result_snapshots(job_id,video_id,stage_id,generation,outcome,
                    result_bytes,result_sha256,result_size,manifest_bytes,manifest_sha256,manifest_size);
            """)
            conn.execute("INSERT INTO task_jobs VALUES (?,?)", (job, json.dumps(config)))
            conn.execute("INSERT INTO task_videos VALUES (?,'video',?,?,'succeeded')",
                         (job, fingerprint_video(source), str(source)))
            result_path = folder / "film_result.json"
            for kind, doc in artifacts.items():
                path = result_path if kind == "result" else root / (kind + ".json")
                path.write_bytes(json.dumps(doc).encode())
                conn.execute("INSERT INTO task_stages VALUES (?,?,'video','succeeded',1)", (kind, doc["stage"]))
                conn.execute("INSERT INTO task_artifacts VALUES (?,'video',?,?,?,?,?,?)",
                             (job, kind, kind, str(path), sha256_file(path), path.stat().st_size, doc.get("clip_id")))
            conn.execute("INSERT INTO task_result_snapshots VALUES (?,'video','result',1,'succeeded',?,?,?,?,?,?)",
                         (job, result_path.read_bytes(), sha256_file(result_path), result_path.stat().st_size,
                          manifest, hashlib.sha256(manifest).hexdigest(), len(manifest)))
        options[job + "_db"] = db
        options[job + "_job"] = job
        if job == "baseline":
            options["baseline_result_sha256"] = sha256_file(result_path)
    return options


def test_same_job_is_not_an_independent_comparison(tmp_path):
    options = _comparison(tmp_path)
    options.update(candidate_job=options["baseline_job"], candidate_db=options["baseline_db"])
    with pytest.raises(ValueError, match="distinct jobs"):
        verify_outputs.verify_and_publish(**options)
    assert not options["output"].exists()


def test_different_jobs_sharing_exports_cannot_pass_as_independent(tmp_path):
    options = _comparison(tmp_path, shared_exports=True)
    with pytest.raises(ValueError, match="distinct export directories"):
        verify_outputs.verify_and_publish(**options)
    assert not options["output"].exists()


@pytest.mark.parametrize("clips", [None, {}, [None], ["invalid"]])
def test_malformed_synthesis_uses_baseline_for_candidate_only(tmp_path, clips):
    options = _comparison(tmp_path, malformed_job="candidate", bad_clips=clips)
    receipt = verify_outputs.verify_and_publish(**options)
    assert receipt["selected"] == "baseline"
    assert receipt["differences"] == ["candidate_integrity"]
    assert "synthesize_manifest clips" in receipt["candidate_error"]
    assert sha256_file(options["output"] / "exports/film_result.json") == options["baseline_result_sha256"]


def test_malformed_baseline_synthesis_stops_publication(tmp_path):
    options = _comparison(tmp_path, malformed_job="baseline", bad_clips=None)
    with pytest.raises(ValueError, match="synthesize_manifest clips"):
        verify_outputs.verify_and_publish(**options)
    assert not options["output"].exists()


def test_distinct_directories_still_require_byte_identical_result_json(tmp_path):
    options = _comparison(tmp_path)
    receipt = verify_outputs.verify_and_publish(**options)
    assert receipt["selected"] == "baseline"
    assert receipt["differences"] == ["result_file"]
    assert receipt["matches_by_name_and_bytes"] == 1
    assert sha256_file(options["output"] / "exports/film_result.json") == options["baseline_result_sha256"]
