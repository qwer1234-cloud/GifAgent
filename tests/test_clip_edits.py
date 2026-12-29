from __future__ import annotations

import csv
import hashlib
import io
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app import db
from app.routers import clip_edits as routes
from app.services import clip_edits


@pytest.fixture(scope="module")
def video_bytes(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required for the source-editor integration tests")
    video = tmp_path_factory.mktemp("clip-editor-media") / "source.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=128x80:rate=12:duration=4", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(video)], check=True, timeout=40)
    return video.read_bytes()


@pytest.fixture
def api(tmp_path, monkeypatch, video_bytes):
    library = tmp_path / "library.db"
    monkeypatch.setattr(db, "DB_PATH", str(library))
    monkeypatch.setattr(routes, "_export_base", lambda: tmp_path / "exports")
    monkeypatch.setenv("GIFAGENT_PREVIEW_CACHE", str(tmp_path / "preview-cache"))
    db.init_db(apply_preference=True)
    video = tmp_path / "原片, A.mp4"
    video.write_bytes(video_bytes)
    with closing(db.get_connection()) as conn, conn:
        conn.execute("""INSERT INTO candidate_gifs(candidate_id,source_run_id,source_run_candidate_id,
            source_video_sha256,source_video_path,start_sec,end_sec,status) VALUES ('c1','run','r1',?,?,1,2,'liked')""",
                     (hashlib.sha256(video_bytes).hexdigest(), str(video)))
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        yield client, video, library


def _open(client, **kwargs):
    response = client.post("/api/clip-edits/open", json=kwargs)
    assert response.status_code == 200, response.text
    data = response.json()
    return data, "/api/clip-edits/sources/" + data["source"]["source_id"]


def test_candidate_edit_roundtrip_and_manual_miss(api):
    client, video, library = api
    data, url = _open(client, candidate_id="c1")
    assert data["source"]["online"] and data["source"]["duration_sec"] == 4
    assert data["candidate"]["start_sec"] == 1
    payload = {"candidate_id": "c1", "start_sec": 0.8, "end_sec": 2.25, "label": '开始, "转向"'}
    original = client.post(url + "/segments", json=payload).json()
    assert original["origin"] == "candidate"
    assert original["machine_start_sec"] == 1 and original["machine_end_sec"] == 2
    assert client.post(url + "/segments", json=payload).json() == original
    rows = list(csv.reader(io.StringIO(client.get(url + "/segments.csv").text)))
    assert len(rows) == 1 and rows[0][0:2] == ["0.8", "2.25"]
    assert original["label"] in rows[0][2] and original["edit_id"] in rows[0][2]
    rows[0][0] = "0.92"
    text = io.StringIO(newline="")
    csv.writer(text).writerows(rows)
    edited_csv = text.getvalue()
    for count in ("imported", "unchanged"):
        assert client.post(url + "/import", json={"csv_text": edited_csv}).json()[count] == 1
    last = client.get(url).json()["segments"][0]
    assert last["edit_id"] == original["edit_id"] and last["revision"] == 2 and last["start_sec"] == 0.92
    assert last["machine_start_sec"] == 1 and last["machine_end_sec"] == 2 and last["label"] == payload["label"]
    stale = {**payload, "end_sec": 3, "revision": 1}
    assert client.post(url + "/segments", json=stale).status_code == 409
    assert client.post(url + "/import", json={"csv_text": edited_csv.replace("0.92", "0.82")}).status_code == 409
    manual = {"start_sec": 3.1, "end_sec": 3.87, "label": "漏选"}
    added = client.post(url + "/segments", json=manual).json()
    assert added["edit_id"] != last["edit_id"] and added["machine_start_sec"] is None
    assert added["candidate_id"] is None and added["origin"] == "manual"
    assert client.post(url + "/segments", json=manual).json() == added
    opened, same = _open(client, video_path=str(video))
    assert same == url and len(opened["segments"]) == 2
    with closing(sqlite3.connect(library)) as conn:
        assert conn.execute("SELECT start_sec,end_sec,status FROM candidate_gifs").fetchall() == [(1, 2, "liked")]


def test_csv_checks_whole_file_and_reports_markers(api):
    client, _, _ = api
    _, url = _open(client, candidate_id="c1")
    lines = '\ufeff,1.23,"逗号,引号""与换行\n都保留"\r\n1.4,,书签\r\n'
    assert client.post(url + "/import", json={"csv_text": lines}).json() == {
        "imported": 1, "unchanged": 0, "skipped_markers": 1}
    assert client.post(url + "/import", json={"csv_text": lines}).json()["unchanged"] == 1
    for bad in ("nan,1,bad", "1,inf,bad", "0,6,past end", "3,2,reversed", '0,1,"unclosed'):
        response = client.post(url + "/import", json={"csv_text": "2,3,临时\n" + bad})
        assert response.status_code == 422 and "第 2 行" in response.json()["detail"]
    stored = client.get(url).json()["segments"]
    assert len(stored) == 1 and stored[0]["label"] == '逗号,引号"与换行\n都保留'
    for start, end in [(True, 1), (0, 5), (4.0000001, 4.0000002), (-1, 1)]:
        assert client.post(url + "/segments", json={"start_sec": start, "end_sec": end}).status_code == 422


def test_offline_candidate_relink_and_changed_file_identity(api, tmp_path):
    client, path, library = api
    recovered = path.rename(tmp_path / "renamed.mp4")
    data, url = _open(client, candidate_id="c1")
    assert data["source"]["online"] is False
    assert client.get(url + "/media").status_code == 404
    assert client.post(url + "/segments", json={"candidate_id": "c1", "start_sec": 1, "end_sec": 2}).status_code == 200
    wrong = tmp_path / "other.mp4"
    wrong.write_bytes(recovered.read_bytes() + b"other contents")
    assert client.post(url + "/relink", json={"video_path": str(wrong)}).status_code == 409
    _, prior = _open(client, video_path=str(recovered))
    client.post(prior + "/segments", json={"start_sec": 2.4, "end_sec": 3, "label": "漏选"}).raise_for_status()
    snap = client.post(url + "/relink", json={"video_path": str(recovered)}).json()
    assert snap["source"]["online"] and len(snap["segments"]) == 2
    assert client.get(prior).json()["source"]["source_id"] == snap["source"]["source_id"]
    reopened, _ = _open(client, candidate_id="c1")
    assert reopened["source"]["video_path"] == str(recovered)
    with closing(sqlite3.connect(library)) as conn:
        assert conn.execute("SELECT source_video_path FROM candidate_gifs").fetchone()[0] == str(path)
    recovered.write_bytes(wrong.read_bytes())
    assert not client.get(url).json()["source"]["online"]
    assert client.get(url + "/media").status_code == 409
    assert client.post(url + "/relink", json={"video_path": str(wrong)}).status_code == 409


@pytest.mark.parametrize("legacy_run", ["filesystem-folder-import", "pipeline-materialize"])
def test_legacy_path_hashes_allow_explicit_relink(api, tmp_path, legacy_run):
    client, path, library = api
    missing = tmp_path / "gone" / "video"
    fake_key = str(missing.parent) if legacy_run == "filesystem-folder-import" else os.path.normpath(str(missing))
    with closing(sqlite3.connect(library)) as conn, conn:
        conn.execute("UPDATE candidate_gifs SET source_video_path=?,source_run_id=?,source_video_sha256=?",
                     (str(missing), legacy_run, hashlib.sha256(fake_key.encode()).hexdigest()))
    old, url = _open(client, candidate_id="c1")
    assert not old["source"]["online"]
    assert client.post(url + "/relink", json={"video_path": str(path)}).json()["source"]["online"]
    assert _open(client, video_path=str(path))[1] == url


def test_stream_preview_and_real_animated_exports(api):
    client, video, _ = api
    _, url = _open(client, video_path=str(video))
    assert client.get(url + "/media", headers={"Range": "bytes=0-23"}).content == video.read_bytes()[:24]
    response = client.get(url + "/preview", params={"start_sec": 0.3, "end_sec": 1.7})
    assert response.status_code == 200 and b"ftyp" in response.content[:32]
    assert not client.get(url + "/preview", params={"start_sec": 1, "end_sec": 6}).is_success
    for fmt in ["gif", "webp"]:
        response = client.post(url + "/export", json={"start_sec": 1, "end_sec": 2.5, "format": fmt})
        assert response.status_code == 200, response.text
        export = response.json()
        assert Path(export["file_path"]).parent == video.parent / "exports" / "clips"
        content = client.get(export["download_url"]).content
        assert hashlib.sha256(content).hexdigest() == export["sha256"]
        with Image.open(io.BytesIO(content)) as image:
            assert image.format == fmt.upper() and image.n_frames == export["frames"] >= 2
            image.seek(image.n_frames - 1)
            image.load()
        assert export["quality"] == (80 if fmt == "webp" else None)
    assert client.get("/api/clip-edits/exports/config.yaml").status_code == 404


def test_links_and_stale_source_checks(api, monkeypatch):
    from app.ui.tabs.review import _source_review_links
    links = _source_review_links("a & b/中")
    assert "/clip-editor?candidate_id=a+%26+b%2F%E4%B8%AD" in links
    assert "/favorite-search?candidate_id=a+%26+b%2F%E4%B8%AD" in links
    client, video, _ = api
    client.get("/clip-editor").raise_for_status()
    real_digest = clip_edits.source_sha256
    calls = []

    def digest(path):
        calls.append(path)
        return real_digest(path)

    monkeypatch.setattr(clip_edits, "source_sha256", digest)
    _, url = _open(client, video_path=str(video))
    _open(client, candidate_id="c1")
    client.get(url + "/media").raise_for_status()
    assert calls == [video]


def test_favorite_search_link_checks_hash_before_first_open(api):
    client, video, library = api
    remembered = hashlib.sha256(video.read_bytes()).hexdigest()
    video.write_bytes(video.read_bytes() + b"replacement")
    response = client.post("/api/clip-edits/open", json={"video_path": str(video), "video_sha256": remembered})
    assert response.status_code == 409
    with closing(sqlite3.connect(library)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM clip_edit_sources").fetchone()[0] == 0
    current = hashlib.sha256(video.read_bytes()).hexdigest()
    assert _open(client, video_path=str(video), video_sha256=current)[0]["source"]["online"]
    assert client.post("/api/clip-edits/open", json={"candidate_id": "c1", "video_sha256": current}).status_code == 422
    assert client.post("/api/clip-edits/open", json={"video_path": str(video), "video_sha256": "bad"}).status_code == 422


def test_reused_path_does_not_open_relinked_file_or_attach_wrong_candidate(api, tmp_path):
    client, video, library = api
    _, url = _open(client, candidate_id="c1")
    moved = video.rename(tmp_path / "moved.mp4")
    client.post(url + "/relink", json={"video_path": str(moved)}).raise_for_status()
    video.write_bytes(moved.read_bytes() + b"new movie")
    digest = hashlib.sha256(video.read_bytes()).hexdigest()
    for payload in ({"video_path": str(video)}, {"video_path": str(video), "video_sha256": digest}):
        assert client.post("/api/clip-edits/open", json=payload).status_code == 409
    # The original candidate still resolves through the previous path alias.
    assert _open(client, candidate_id="c1")[0]["source"]["video_path"] == str(moved)
    with closing(sqlite3.connect(library)) as conn, conn:
        conn.execute("""INSERT INTO candidate_gifs(candidate_id,source_run_id,source_run_candidate_id,
            source_video_sha256,source_video_path,start_sec,end_sec,status) VALUES ('c2','run','r2',?,?,1,2,'liked')""",
                     (digest, str(video)))
    response = client.post(url + "/segments", json={"candidate_id": "c2", "start_sec": 1, "end_sec": 2})
    assert response.status_code == 409
    assert client.get(url).json()["segments"] == []


def test_mixed_candidate_and_edit_id_never_overwrites_another_segment(api):
    client, _, library = api
    _, url = _open(client, candidate_id="c1")
    with closing(sqlite3.connect(library)) as conn, conn:
        conn.execute("""INSERT INTO candidate_gifs(candidate_id,source_run_id,source_run_candidate_id,
            source_video_sha256,source_video_path,start_sec,end_sec,status)
            SELECT 'c2','run','r2',source_video_sha256,source_video_path,2,3,'liked' FROM candidate_gifs
            WHERE candidate_id='c1'""")
    rows = [client.post(url + "/segments", json={"candidate_id": f"c{i}", "start_sec": i, "end_sec": i+1}).json()
            for i in (1, 2)]
    response = client.post(url + "/segments", json={"candidate_id": "c2", "edit_id": rows[0]["edit_id"],
                           "revision": rows[0]["revision"], "start_sec": 0.2, "end_sec": 1.5})
    assert response.status_code == 409
    assert client.get(url).json()["segments"] == rows


def test_preview_cache_rejects_same_size_same_mtime_replacement(tmp_path, monkeypatch):
    from app.services import clip_previews

    video = tmp_path / "video.mp4"
    video.write_bytes(b"red")
    original = video.stat()
    calls = []

    def render(command, **kwargs):
        calls.append(video.read_bytes())
        Path(command[-1]).write_bytes(calls[-1])

    monkeypatch.setattr(clip_previews.subprocess, "run", render)
    cache = tmp_path / "cache"
    for _ in range(2):
        assert clip_previews.render_context_mp4(video, 0, 1, cache_root=cache).read_bytes() == b"red"
    other = tmp_path / "other.mp4"
    other.write_bytes(b"new")
    os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
    other.replace(video)
    assert clip_previews.render_context_mp4(video, 0, 1, cache_root=cache).read_bytes() == b"new"
    assert calls == [b"red", b"new"]
