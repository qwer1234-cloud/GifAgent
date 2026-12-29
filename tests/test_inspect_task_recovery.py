"""All inputs here are synthetic. The diagnostic itself never initializes a database."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app.task_engine.schema import _DDL, apply_task_schema
from scripts import inspect_task_recovery as tool


@contextmanager
def _fixture(db_path, *, version=5):
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        if version == 4:
            db.executescript(_DDL)
            db.execute("ALTER TABLE task_artifacts ADD COLUMN stage_id TEXT")
            db.execute("ALTER TABLE task_artifacts ADD COLUMN artifact_kind TEXT NOT NULL DEFAULT 'generic'")
            db.execute("CREATE UNIQUE INDEX uq_artifact_stage_identity ON task_artifacts "
                       "(stage_id, artifact_kind, COALESCE(clip_id,''), path) WHERE stage_id IS NOT NULL")
            db.execute("INSERT INTO task_migrations VALUES (3,'a'),(4,'b')")
        else:
            apply_task_schema(db)
        db.execute("INSERT INTO task_jobs (job_id,directory,directory_key,config_json,status,created_at,updated_at)"
                   " VALUES ('private-job','private-dir','dir','private-caption','running','a','b')")
        if version == 5:
            db.execute("UPDATE task_jobs SET initialization_state='complete'")
        db.execute("INSERT INTO task_videos VALUES "
                   "('private-video','private-job','C:/private/movie.mp4','f','running','a','b')")
        yield db
        db.commit()


def _add(db, stage, status="succeeded", *, sid="s", clip=None, deadline=None):
    db.execute("INSERT INTO task_stages(stage_id,video_id,stage_name,clip_id,input_key,status,"
               "retry_at,lease_expires_at,created_at,updated_at) VALUES (?, 'private-video', ?, ?, ?, ?, ?, ?, 'a','b')",
               (sid, stage, clip, sid, status, deadline, deadline))


def _mark(db, sid, name, kind, clip=None):
    db.execute("INSERT INTO task_artifacts VALUES (?, 'private-job','private-video',?,?,"
               "'C:/private/unknown.json','x',2,'{}','a',?,?)", (sid + kind, name, clip, sid, kind))


def _snapshot(db, *, version=1, owner="c:\\private\\MOVIE.mp4", count=1):
    doc = {"video_path": owner, "gif_count": 1, "succeeded": [{
        "clip_id": "a", "start_ts": 0, "end_ts": 3, "size_bytes": 5, "sha256": "a" * 64,
        "formal_path": "C:/private/not-there.webp", "caption": "private-caption",
    }]}
    if version:
        doc.update(schema_version=version, stage="materialize")
    result = json.dumps(doc).encode()
    manifest = json.dumps({"gif_count": count, "failed_count": 0, "cancelled_count": 0}).encode()
    db.execute("INSERT INTO task_result_snapshots VALUES "
               "('s',0,'private-job','private-video',?,?,?,?,?,?,?,'succeeded','a')",
               (result, hashlib.sha256(result).hexdigest(), len(result),
                manifest, hashlib.sha256(manifest).hexdigest(), len(manifest), version))


def _files(root):
    return {p.name: (p.stat().st_mtime_ns, p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.iterdir()}


def _checked(path):
    before = _files(path.parent)
    report = tool.inspect_database(path)
    assert _files(path.parent) == before
    assert "private" not in json.dumps(report)
    return report


@pytest.mark.parametrize("version", [0, 1])
def test_closed_wal_database_verified_without_traversing_paths(tmp_path, version, monkeypatch):
    path = tmp_path / "检查 #50%.db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db, version=version)
    before = _files(tmp_path)
    assert len(before) == 1
    real_connect = sqlite3.connect
    calls = []

    def read_only(database, **kwargs):
        assert database == path.as_uri() + "?mode=ro&immutable=1"
        assert kwargs["uri"] is True
        calls.append(database)
        return real_connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only)
    report = _checked(path)
    assert report.get("layout") == 5, report
    video = report["jobs"][0]["videos"][0]
    assert video["snapshot"] == "verified" and not video["issues"]
    assert len(calls) == 1
    assert _files(tmp_path) == before


@pytest.mark.parametrize("field,updates,expected", [
    ("manifest", {"schema_version": 999}, "invalid_format"),
    ("manifest", {"schema_version": True}, "invalid_format"),
    ("manifest", {"schema_version": 1.0}, "invalid_format"),
    ("result", {"schema_version": True}, "invalid_format"),
    ("result", {"schema_version": 1.0}, "invalid_format"),
    ("result", {"schema_version": None}, "invalid_format"),
    ("manifest", {"failed_count": 7}, "invalid_json"),
    ("manifest", {"cancelled_count": 2}, "invalid_json"),
    ("result", {"failed": None}, "invalid_json"),
    ("result", {"cancelled": None}, "invalid_json"),
    ("result", {"score": float("nan")}, "invalid_json"),
    ("manifest", {"stage": None}, "invalid_json"),
    ("manifest", {"schema_version": 1, "stage": "materialize"}, "verified"),
    ("result", {"failed": [], "cancelled": []}, "verified"),
    ("manifest", "duplicate", "invalid_json"),
    ("result", "duplicate", "invalid_json"),
])
def test_valid_hashes_do_not_substitute_for_snapshot_structure(tmp_path, field, updates, expected):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db)
        previous = db.execute(f"SELECT {field}_bytes FROM task_result_snapshots").fetchone()[0]
        if updates == "duplicate":
            data = b'{"gif_count": 17,' + previous[1:]
        else:
            data = json.dumps({**json.loads(previous), **updates}).encode()
        db.execute(f"UPDATE task_result_snapshots SET {field}_bytes=?, {field}_size=?, {field}_sha256=?",
                   (data, len(data), hashlib.sha256(data).hexdigest()))
    video = _checked(path)["jobs"][0]["videos"][0]
    assert video["snapshot"] == expected


@pytest.mark.parametrize("registered", [True, False])
def test_legacy_no_migration_or_external_fallback(tmp_path, registered):
    path = tmp_path / "legacy.db"
    with _fixture(path, version=4) as db:
        _add(db, "materialize")
        if registered:
            _mark(db, "s", "materialize", "result")
    report = _checked(path)
    assert report["layout"] == 4 and report["jobs"][0]["legacy"]
    assert report["jobs"][0]["videos"][0]["snapshot"] == (
        "legacy_external_unchecked" if registered else "legacy_no_result"
    )


def test_no_io_for_catalog_paths_and_no_default_location(tmp_path, monkeypatch):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db)
    original = os.path.abspath

    def checked(name):
        assert "private" not in str(name)
        return original(name)

    def guard(function):
        def call(target, *args, **kwargs):
            assert "private" not in str(target)
            return function(target, *args, **kwargs)
        return call

    monkeypatch.setattr(os.path, "abspath", checked)
    for member in ("open", "stat", "resolve", "iterdir"):
        monkeypatch.setattr(Path, member, guard(getattr(Path, member)))
    monkeypatch.setenv("GIFAGENT_TASK_DB", str(tmp_path / "private-default.db"))
    assert _checked(path)["jobs"][0]["videos"][0]["snapshot"] == "verified"


@pytest.mark.parametrize("registered", [True, False])
def test_crash_between_ranking_and_successor(tmp_path, registered):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "rank_dedup")
        if registered:
            _mark(db, "s", "rank_dedup", "rank_dedup_manifest")
    video = _checked(path)["jobs"][0]["videos"][0]
    assert video["snapshot"] == "no_materialize"
    assert video["issues"] == ([] if registered else ["missing_rank_dedup_manifest"])


def test_size_cap_before_reading_result_blobs(tmp_path, monkeypatch):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db)
    monkeypatch.setattr(tool, "MAX_JOB_SNAPSHOT_BYTES", 1)
    assert _checked(path)["jobs"][0]["videos"][0]["snapshot"] == "size_limit"


def test_failed_hash_check_consumes_job_read_limit(tmp_path, monkeypatch):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db)
        limit = db.execute("SELECT result_size+manifest_size FROM task_result_snapshots").fetchone()[0]
        db.execute("INSERT INTO task_videos VALUES "
                   "('v2','private-job','C:/private/z.mp4','f2','running','a','b')")
        db.execute("INSERT INTO task_stages(stage_id,video_id,stage_name,input_key,status,created_at,updated_at)"
                   " VALUES ('s2','v2','materialize','s2','succeeded','a','b')")
        db.execute("INSERT INTO task_result_snapshots "
                   "SELECT 's2',generation,job_id,'v2',result_bytes,result_sha256,result_size,"
                   "manifest_bytes,manifest_sha256,manifest_size,format_version,outcome,created_at "
                   "FROM task_result_snapshots WHERE stage_id='s'")
        db.execute("UPDATE task_result_snapshots SET result_sha256='bad' WHERE stage_id='s'")
    monkeypatch.setattr(tool, "MAX_JOB_SNAPSHOT_BYTES", limit)
    videos = _checked(path)["jobs"][0]["videos"]
    assert [v["snapshot"] for v in videos] == ["invalid_hash", "size_limit"]


@pytest.mark.parametrize("sql,expected", [
    ("UPDATE task_result_snapshots SET result_sha256='bad'", "invalid_hash"),
    ("UPDATE task_result_snapshots SET manifest_size=12", "invalid_size"),
    ("UPDATE task_result_snapshots SET job_id='wrong'", "owner_mismatch"),
    ("UPDATE task_result_snapshots SET format_version=0", "invalid_format"),
    ("UPDATE task_result_snapshots SET outcome='needs_attention'", "invalid_outcome"),
    ("UPDATE task_stages SET result_generation=1", "missing"),
    ("UPDATE task_stages SET status='retry_wait'", "hidden"),
    ("UPDATE task_stages SET status='cancelled'", "hidden"),
])
def test_snapshot_integrity_and_current_generation(tmp_path, sql, expected):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db)
        db.execute(sql)
        _mark(db, "s", "materialize", "result")
    assert _checked(path)["jobs"][0]["videos"][0]["snapshot"] == expected


@pytest.mark.parametrize("count,owner,state,issues", [
    (2, "other", "invalid_json", []),
    (1, "C:/private/different.mp4", "verified", ["snapshot_source_differs"]),
    (1, "", "verified", ["snapshot_source_unknown"]),
])
def test_pair_validation_and_path_disagreement(tmp_path, count, owner, state, issues):
    path = tmp_path / "db"
    with _fixture(path) as db:
        _add(db, "materialize")
        _snapshot(db, count=count, owner=owner)
    video = _checked(path)["jobs"][0]["videos"][0]
    assert (video["snapshot"], video["issues"]) == (state, issues)


def test_queued_work_and_missing_stage_registrations(tmp_path):
    path = tmp_path / "db"
    past, future = "2010-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"
    with _fixture(path) as db:
        _add(db, "rank_dedup", sid="r")
        _add(db, "gif_clip", sid="a", clip="a")
        _mark(db, "a", "gif_clip", "gif_file", "a")
        _add(db, "gif_clip", "retry_wait", sid="b", clip="b", deadline=past)
        _add(db, "gif_clip", "retry_wait", sid="c", clip="c", deadline=future)
        _add(db, "gif_clip", "running", sid="d", clip="d", deadline=past)
        _add(db, "gif_clip", "leased", sid="e", clip="e", deadline=future)
        _add(db, "gif_clip", "leased", sid="f", clip="f", deadline="malformed")
        _add(db, "materialize", "pending")
        db.execute("INSERT INTO task_commands VALUES ('id','private-job','cancel','{}','pending','a')")
    job = _checked(path)["jobs"][0]
    assert job["commands"] == ["cancel"]
    video = job["videos"][0]
    assert video["issues"] == ["missing_gif_clip_manifest", "missing_rank_dedup_manifest"]
    for name in ("retry_due", "retry_wait", "lease_expired", "lease_active", "invalid_lease_time"):
        assert video["stages"]["gif_clip." + name] == 1


def test_real_uncheckpointed_wal_is_not_ignored(tmp_path):
    path = tmp_path / "db"
    with _fixture(path) as db:
        db.commit()
        assert (tmp_path / "db-wal").stat().st_size > 0
        assert (tmp_path / "db-shm").exists()
        assert _checked(path) == {"inspection": "blocked", "reason": "sidecar-wal"}


@pytest.mark.parametrize("version", [4, 5])
def test_closed_copy_with_committed_wal_refused_under_either_leaf_name(tmp_path, version):
    path = tmp_path / "long task database filename.db"
    with _fixture(path, version=version) as db:
        _add(db, "materialize")
        if version == 5:
            _snapshot(db)

    names = [path]
    if os.name == "nt":
        import ctypes

        # The volume may not generate short names. Try the real alias when available.
        buf = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
        if 0 < length < len(buf):
            short = path.with_name(Path(buf.value).name)
            if short != path:
                names.append(short)

    for writer_path in names:
        with closing(sqlite3.connect(writer_path)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE task_stages SET status='pending'")
            writer.commit()
            # Reproduce a crash without leaving any open handles in the test.
            main = path.read_bytes()
            wal = next(tmp_path.glob("*-wal"))
            pending = wal.read_bytes()
            assert pending
        path.write_bytes(main)
        wal.write_bytes(pending)
        for reader_path in names:
            assert _checked(reader_path) == {"inspection": "blocked", "reason": "sidecar-wal"}
        if os.name == "nt":
            for suffix in (".", " "):
                assert _checked(Path(str(path) + suffix))["inspection"] == "blocked"
        # Only the test fixture, after validating unchanged bytes, may consume the WAL.
        with closing(sqlite3.connect(writer_path)) as recovered:
            assert recovered.execute("SELECT status FROM task_stages").fetchone()[0] == "pending"
            recovered.execute("UPDATE task_stages SET status='succeeded'")
            recovered.commit()


def test_read_only_file_and_attention_snapshot(tmp_path):
    path = tmp_path / "read only.db"
    with _fixture(path) as db:
        _add(db, "materialize", status="needs_attention")
        _snapshot(db)
        db.execute("UPDATE task_result_snapshots SET outcome='needs_attention'")
    mode = path.stat().st_mode
    try:
        path.chmod(0o444)
        assert _checked(path)["jobs"][0]["videos"][0]["snapshot"] == "verified"
    finally:
        path.chmod(mode)


if os.name == "nt":
    @pytest.mark.parametrize("suffix", [".", " ", ":stream", "*", "?"])
    def test_ambiguous_windows_paths_blocked_before_filesystem_access(tmp_path, suffix, monkeypatch):
        def unexpected_probe(*args, **kwargs):
            pytest.fail("ambiguous path reached the filesystem")

        import ctypes

        with monkeypatch.context() as patch:
            patch.setattr(ctypes, "WinDLL", unexpected_probe)
            patch.setattr(Path, "lstat", unexpected_probe)
            report = tool.inspect_database(tmp_path / ("private.db" + suffix))
        assert report == {"inspection": "blocked", "reason": "unsafe_database_path"}


@pytest.mark.parametrize("sidecar", ["-wal", "-shm", "-journal"])
def test_even_empty_sidecar_is_conservatively_refused(tmp_path, sidecar):
    path = tmp_path / "db"
    with _fixture(path):
        pass
    (tmp_path / ("db" + sidecar)).touch()
    assert _checked(path)["reason"] == "sidecar" + sidecar


def test_database_locked_by_writer(tmp_path):
    path = tmp_path / "db"
    with _fixture(path):
        pass
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        before = _files(tmp_path)
        p = subprocess.run([sys.executable, "-B", "-m", "scripts.inspect_task_recovery",
                            "--db", str(path), "--json"], capture_output=True, timeout=20)
        assert p.returncode == 2 and json.loads(p.stdout)["reason"] == "locked_or_unreadable"
        assert _files(tmp_path) == before


@pytest.mark.parametrize("schema,reason", [
    ("DROP TABLE task_artifacts", "missing_table_task_artifacts"),
    ("DROP TABLE task_result_snapshots", "incomplete_v5_layout"),
    ("DROP TABLE task_jobs; CREATE VIEW task_jobs AS SELECT load_extension('private') AS job_id",
     "unsafe_table_task_jobs"),
    ("ALTER TABLE task_jobs ADD COLUMN trap TEXT GENERATED ALWAYS AS (lower(status))",
     "unsafe_table_task_jobs"),
])
def test_incomplete_or_unsafe_schema(tmp_path, schema, reason):
    path = tmp_path / "db"
    with _fixture(path) as db:
        db.executescript(schema)
    assert _checked(path) == {"inspection": "blocked", "reason": reason}


def test_cli_requires_db_and_never_uses_environment(tmp_path, monkeypatch, capsys):
    path = tmp_path / "private.db"
    monkeypatch.setenv("GIFAGENT_TASK_DB", str(path))
    with pytest.raises(SystemExit) as exc:
        tool.main([])
    assert exc.value.code == 2
    assert tool.main(["--db", str(path), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["inspection"] == "blocked"
    assert not list(tmp_path.iterdir())
    with _fixture(path) as db:
        _add(db, "private-caption", "pending")
    assert tool.main(["--db", str(path), "--json"]) == 0
    out = capsys.readouterr().out
    assert "private" not in out and json.loads(out)["scope"] == "database_only"
    assert tool.main(["--db", str(path)]) == 0
    assert "private" not in capsys.readouterr().out
