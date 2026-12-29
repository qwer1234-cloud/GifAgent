"""Child of scripts.verify. Launch only a disposable source workbench."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, closing
from importlib import import_module
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

from fastapi import FastAPI
import httpx
from PIL import Image
import uvicorn
import yaml

from scripts.verify.loopback import bound_socket


@contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    with bound_socket() as sock:
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=3))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("Local verification server failed to start")
                time.sleep(0.05)
            yield origin
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise RuntimeError("Verification server did not shut down")


def seed(runtime: Path, provider: str) -> None:
    config = runtime / "configs/models.yaml"
    cfg = yaml.safe_load(config.read_text(encoding="utf-8"))
    cfg["llm"] = {"provider": "ollama", "model": "fixture-model", "base_url": provider}
    cfg["vlm"] = {"provider": "ollama", "model": "fixture-vision", "base_url": provider,
                  "manage_lifecycle": False, "launch_mode": "none"}
    cfg["adaptive"] = {"sampling_mode": "timed", "max_duration": 20}
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    folder = runtime / "data/exports/adaptive_test/fixture"
    folder.mkdir(parents=True)
    for i, color in enumerate(("teal", "coral", "gold")):
        path = folder / f"fixture@@@{i + 1:03d}_{i * 2000}ms-{i * 2000 + 1500}ms.webp"
        Image.new("RGB", (160, 120), color).save(path)
    (runtime / "video").mkdir()
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=s=320x180:r=10:d=10", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        str(runtime / "video/fixture.mp4"),
    ], check=True, timeout=30)


def verify_state(runtime: Path, evidence: Path, calls: list[str]) -> None:
    results = json.loads((evidence / "browser.json").read_text(encoding="utf-8"))
    if results["status"] != "PASS" or calls != ["fixture-saved"]:
        raise AssertionError(f"Browser checks or saved provider failed: {calls}")
    with closing(sqlite3.connect(runtime / "data/library.db")) as db:
        ratings = db.execute(
            """SELECT e.target_id, e.rating, e.undone_at IS NOT NULL, c.status, e.note
               FROM preference_events e JOIN candidate_gifs c ON c.candidate_id=e.target_id
               WHERE c.source_run_id!='memory-fixture' ORDER BY e.rowid"""
        ).fetchall()
        if ratings != [
            (results["first_candidate"], "like", 1, "candidate", "Only for the first clip"),
            (results["first_candidate"], "like", 1, "candidate", "favorite"),
            (results["second_candidate"], "like", 1, "candidate", "Only for the second clip"),
        ]:
            raise AssertionError(f"Unexpected votes or drafts after undo: {ratings}")
        favorites = db.execute("SELECT COUNT(*) FROM favorite_gifs").fetchone()[0]
        if favorites:
            raise AssertionError("Undo left an active favorite")
        scores = db.execute(
            """SELECT candidate_id, final_score, status FROM candidate_gifs
               WHERE source_run_id='memory-fixture' AND source_video_sha256='source-0' ORDER BY candidate_id"""
        ).fetchall()
        ordered_votes = db.execute(
            """SELECT target_id, rating, undone_at IS NOT NULL, note FROM preference_events
               WHERE target_id LIKE 'memory-0-%'"""
        ).fetchall()
        if (scores != [(f"memory-0-{i}", .53 - .005 * i, "candidate") for i in range(5)]
                or ordered_votes != [("memory-0-1", "like", 1, "Separate draft on clip 1")]
                or db.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] != 16):
            raise AssertionError(f"Unexpected review state after switching and undo: {ordered_votes}")
        rows = db.execute("SELECT start_sec, end_sec FROM clip_edit_segments").fetchall()
        if rows != [(4.0, 6.0)]:
            raise AssertionError(f"Unexpected saved bounds: {rows}")
    with closing(sqlite3.connect(runtime / "data/task_state.db")) as db:
        jobs = db.execute("SELECT job_id, config_json FROM task_jobs").fetchall()
        if len(jobs) != 1 or json.loads(jobs[0][1])["adaptive"]["sampling_mode"] != "timed":
            raise AssertionError("Expected exactly one timed job")
        cancel = db.execute("SELECT job_id, kind FROM task_commands WHERE kind='cancel'").fetchall()
        if cancel != [(jobs[0][0], "cancel")]:
            raise AssertionError("Expected cancellation of the same job")
    export = Path(results["export"]).resolve(strict=True)
    if not export.is_relative_to(runtime / "exports"):
        raise AssertionError("WebP outside the disposable export root")
    with Image.open(export) as clip:
        if clip.format != "WEBP" or clip.n_frames != 20:
            raise AssertionError("Expected 20 frames for a 2s cut at 10fps")
        duration = 0
        for frame in range(clip.n_frames):
            clip.seek(frame)
            clip.load()
            duration += clip.info["duration"]
        if duration != 2000:
            raise AssertionError(f"Unexpected duration {duration}ms")
    if (runtime / "data/current_config.json").exists():
        raise AssertionError("Unexpected champion promoted")
    (evidence / "selection.webp").write_bytes(export.read_bytes())
    (evidence / "state.json").write_text(json.dumps({
        "candidate_id": ratings[0][0], "rating": ratings[0][1], "undone": bool(ratings[0][2]),
        "status_after_undo": ratings[0][3], "submitted_note": ratings[0][4],
        "undone_review_votes": ratings, "favorites_after_undo": favorites,
        "saved_bounds": rows, "webp_frames": 20, "duration_ms": duration,
        "model_stub_calls": calls, "cancel_requested": jobs[0][0],
        "memory_preview_unchanged": scores, "undone_recommendation_votes": ordered_votes,
    }, indent=2), encoding="utf-8")


def main() -> None:
    sitecustomize = import_module("sitecustomize")

    runtime = Path.cwd().resolve()
    evidence = runtime.parent
    if not sitecustomize.OFFLINE_REGRESSION or not runtime.name.startswith("runtime-"):
        raise RuntimeError("Use python -m scripts.verify ui")
    for name in ("GIFAGENT_CONFIG", "GIFAGENT_TASK_DB", "GIFAGENT_LIBRARY_DB", "GIFAGENT_QUALITY_DB"):
        if not Path(os.environ[name]).resolve().is_relative_to(runtime):
            raise RuntimeError(f"Not isolated: {name}")
    if any((runtime / "data").iterdir()):
        raise RuntimeError("Expected an empty verification data directory")

    calls: list[str] = []
    stub = FastAPI()

    @stub.post("/api/generate")
    def generate(body: dict[str, str | bool | dict[str, object]]) -> dict[str, str]:
        calls.append(str(body["model"]))
        return {"response": "OK fixture"}

    with serve(stub) as provider:
        seed(runtime, provider)
        from app.main import app
        from app import db
        from app.ui import api_client
        from scripts.verify.memory_fixture import populate

        if Path(db.DB_PATH).resolve() != runtime / "data/library.db":
            raise RuntimeError("Library mismatch")

        @app.post("/_verify/memory")
        def seed_memory() -> dict[str, bool]:
            with closing(db.get_connection()) as library, library:
                populate(library, runtime / "data/memory")
            return {"seeded": True}

        with serve(app) as api:
            status = httpx.get(api + "/api/status", timeout=15).raise_for_status().json()
            if status["media_count"] != 0 or status["indexed_vectors"] != 0:
                raise RuntimeError("Expected a fresh library")
            api_client.API_BASE = api
            from app.ui.candidate_review import app as ui
            from app.ui.workbench import launch_kwargs

            with bound_socket() as sock:
                port = sock.getsockname()[1]
            kwargs = launch_kwargs()
            kwargs.update(server_port=port, prevent_thread_lock=True, quiet=True, share=False)
            try:
                ui.launch(**kwargs)
                address = f"http://127.0.0.1:{port}"
                httpx.get(address + "/config", timeout=10).raise_for_status()
                subprocess.run([
                    "node", str(Path(__file__).with_name("browser.cjs")), address, api,
                ], check=True, timeout=180)
                verify_state(runtime, evidence, calls)
            finally:
                ui.close()


if __name__ == "__main__":
    main()
