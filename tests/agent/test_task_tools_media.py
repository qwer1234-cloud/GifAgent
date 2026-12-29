"""Task tools media acceptance: real FFmpeg, real Worker, controlled models.

The model-visible requests are replaced by deterministic HTTP stubs;
every stage runs through the real production adapter and the real
TaskWorker.  The job must reach all eight stages, publish decodable
GIFs, persist durable snapshots, and stay queryable after the source,
export and work directories are deleted inside the temporary root.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from scripts.verify.loopback import http_stub

from app.agent.tool_context import ToolContext
from app.task_engine.execution_models import (
    AccessContext,
    ScopeSnapshot,
    SubmissionContext,
)
from app.task_engine.execution_scopes import register_scope
from app.task_engine.repository import TaskRepository
from app.task_engine.schema import connect_task_db

pytest.importorskip("langchain_core")

from app.agent.task_tools import build_task_tools  # noqa: E402

NAMESPACE = "demo-ns"


def test_documented_synthetic_demo_works_without_model_files_or_keys(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts/demo_task_tools.py"
    root = tmp_path / "demo"
    env = dict(os.environ, LIGHTHOUSE_PYTHON=str(tmp_path / "no-model-runtime.exe"))
    for key in ("DEMO_LLM_API_KEY", "OPENAI_API_KEY", "GIFAGENT_LIBRARY_INGEST"):
        env.pop(key, None)
    cmd = [sys.executable, "-B", str(script), "--synthetic", "--work-root", str(root)]
    result = subprocess.run(cmd, env=env, capture_output=True, timeout=180)
    assert result.returncode == 0, (result.stdout + result.stderr).decode("utf-8", "replace")[-3000:]
    assert b"total=1 complete=True" in result.stdout
    assert b"file_available=True integrity=verified" in result.stdout
    assert b"second query: total=1" in result.stdout and b"available=0" in result.stdout
    assert (root / "task_state.db").is_file()
    assert not any((root / folder).exists() for folder in ("src", "exports", "task_work"))


def test_demo_rejects_an_existing_workload_before_creating_media(tmp_path, monkeypatch):
    from scripts import demo_task_tools

    existing = tmp_path / "src" / "note.txt"
    existing.parent.mkdir()
    existing.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["demo", "--synthetic", "--work-root", str(tmp_path)])
    monkeypatch.setattr(demo_task_tools, "_create_synthetic_video", lambda *_: pytest.fail("unsafe root"))
    with pytest.raises(SystemExit) as error:
        demo_task_tools.main()
    assert error.value.code == 2
    assert existing.read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "task_state.db").exists()


# ---------------------------------------------------------------------------
# Deterministic HTTP stubs (same pattern as the production chain tests)
# ---------------------------------------------------------------------------


class _StubServer:
    def __init__(self, response_payload: dict):
        self.response_payload = response_payload
        self.requests: list[dict] = []
        from http.server import BaseHTTPRequestHandler

        server = self

        class _Handler(BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body) if body else {}
                except Exception:
                    payload = {}
                server.requests.append({"path": self.path})
                resp = json.dumps(server.response_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def do_POST(self):
                self._handle()

            def do_GET(self):
                self._handle()

            def log_message(self, *args):
                pass

        self._server = http_stub(_Handler)
        self.port = self._server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", self.port), 0.2):
                    return
            except OSError:
                time.sleep(0.02)

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


_VLM_RESP = {
    "response": json.dumps(
        {
            "caption": "A cinematic frame with dramatic lighting.",
            "emotional_core": "awe",
            "gif_worthiness": 0.9,
            "aesthetic_notes": ["contrast"],
            "reason": "dramatic moment",
        }
    )
}

_VLM_LOW = {
    "response": json.dumps(
        {
            "caption": "A frame.",
            "emotional_core": "neutral",
            "gif_worthiness": 0.1,
            "aesthetic_notes": [],
            "reason": "nothing",
        }
    )
}

_LLM_RESP = {
    "choices": [
        {
            "message": {
                "content": json.dumps(
                    {
                        "summary": "A dramatic scene with strong visual impact.",
                        "tags": ["dramatic", "cinematic"],
                    }
                )
            }
        }
    ]
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_test_video(tmp_path: Path, duration: float = 10.0) -> Path:
    video_path = tmp_path / "test.mp4"
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            f"testsrc=d={duration}:r=10:s=128x128",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-t", str(duration), str(video_path),
        ],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0 or not video_path.exists():
        pytest.fail(
            "FFmpeg unavailable — task tool media validation BLOCKED: "
            f"{result.stderr[:300]}"
        )
    return video_path


def _make_config(work_base: Path, export_base: Path, vlm_port: int, llm_port: int) -> dict:
    return {
        "task_work_dir": str(work_base),
        "export_base_dir": str(export_base),
        "vlm": {
            "provider": "ollama",
            "model": "deterministic-vlm",
            "base_url": f"http://127.0.0.1:{vlm_port}",
            "manage_lifecycle": False,
            "launch_mode": "none",
            "retry_delay_s": 0.0,
        },
        "adaptive": {
            # This real FFmpeg path uses controlled inference, even on hosts with Lighthouse.
            "sampling_mode": "timed",
            "ranking_mode": "base",
            "sample_interval": 2,
            "max_duration": 20,
            "refine_threshold": 0.6,
            "refine_radius": 1,
            "refine_interval": 1,
            "worthiness_threshold": 0.5,
            "merge_gap": 2,
            "merge_score_threshold": 0.55,
            "gif_fps": 24,
            "gif_max_width": 720,
            "output_ratio": 1.0,
            "max_output": 60,
            "min_duration": 2.0,
            "transition_min_duration_s": 2.0,
            "transition_boundary_margin_s": 0.1,
            "action_guard_enabled": True,
            "action_vlm_verify_enabled": False,
            "action_analysis_version": 1,
            "action_analysis_window_s": 30.0,
            "action_preferred_min_duration_s": 4.0,
            "action_preferred_max_duration_s": 12.0,
            "action_scan_fps": 4.0,
            "action_boundary_confidence_threshold": 0.65,
            "action_loop_adjust_s": 0.75,
            "action_vlm_min_worthiness": 0.60,
            "action_fallback_mode": "fixed_window",
            "potplayer_pbf_enabled": True,
            "embedding_dedup_enabled": False,
            "temporal_dedup_enabled": True,
            "temporal_dedup_min_gap_s": 12,
            "embedding_dedup_threshold": 0.94,
            "clear_output_dir": False,
            "vlm_temperature": 0.65,
            "vlm_top_p": 0.95,
            "vlm_top_k": 60,
            "score_schema_mode": "legacy",
        },
        "preference_memory": {"enabled": False},
        "models": {},
        "database": {"path": ":memory:"},
        "video_paths": [],
        "llm": {
            "provider": "openai_compatible",
            "model": "gpt-mini",
            "base_url": f"http://127.0.0.1:{llm_port}",
            "api_key_env": "OPENAI_API_KEY",
            "temperature": 0.3,
            "max_tokens": 256,
            "timeout_s": 10,
        },
    }


class _MediaHarness:
    """Isolated end-to-end environment: DB, scope, tools, real worker."""

    def __init__(self, tmp_path: Path, monkeypatch, *, vlm_resp: dict):
        self.tmp_path = tmp_path
        self.vlm_stub = _StubServer(vlm_resp)
        self.llm_stub = _StubServer(_LLM_RESP)
        self.vlm_stub.start()
        self.llm_stub.start()

        # Isolation: never touch the real library, task DB or desktop sync.
        monkeypatch.setenv("GIFAGENT_TASK_DB", str(tmp_path / "task_state.db"))
        monkeypatch.setenv("GIFAGENT_LIBRARY_DB", str(tmp_path / "library.db"))
        # The controlled LLM stub stands in for the real provider.
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        import app.task_engine.orchestrator as orch

        monkeypatch.setattr(orch, "request_background_sync", lambda: None)

        import os

        self.source_dir = tmp_path / "src"
        self.source_dir.mkdir(parents=True, exist_ok=True)
        self.work_base = tmp_path / "task_work"
        self.export_base = tmp_path / "exports"
        self.db_path = tmp_path / "task_state.db"

        # Real FFmpeg test video inside the scope directory.
        video = _create_test_video(self.source_dir)

        repo = TaskRepository(connect_task_db(self.db_path))
        self.snapshot = register_scope(
            repo,
            ScopeSnapshot(
                namespace=NAMESPACE,
                scope_id="scope-demo",
                scope_revision=1,
                directory=str(self.source_dir),
                video_paths=(str(video),),
                extensions=(".mp4",),
                base_config=_make_config(
                    self.work_base,
                    self.export_base,
                    self.vlm_stub.port,
                    self.llm_stub.port,
                ),
                max_output_per_video=60,
            ),
        )
        repo.conn.close()

        self.access = AccessContext(
            namespace=NAMESPACE, allowed_scope_ids=frozenset({"scope-demo"})
        )

        def _provider(tool_input):
            return ToolContext(
                access=self.access,
                submission=SubmissionContext(
                    access=self.access, request_key="rk-demo"
                ),
            )

        self.tools = build_task_tools(
            lambda: connect_task_db(self.db_path), _provider
        )
        self._tool_map = {tool.name: tool for tool in self.tools}

    # -- tool wrappers -----------------------------------------------------

    def start(self, **kwargs) -> dict:
        payload = {"scope_id": self.snapshot.scope_id, **kwargs}
        return self._tool_map["start_collection"].invoke(payload)

    def status(self, job_id: str, **kwargs) -> dict:
        return self._tool_map["get_job_status"].invoke(
            {"job_id": job_id, **kwargs}
        )

    def results(self, job_id: str, **kwargs) -> dict:
        return self._tool_map["get_job_results"].invoke(
            {"job_id": job_id, **kwargs}
        )

    # -- worker ------------------------------------------------------------

    def run_worker(self, job_id: str, *, zero_clip: bool = False) -> None:
        from app.task_engine.adaptive_adapter import AdaptivePipelineAdapter
        from app.task_engine.models import RetryPolicy
        from app.task_engine.orchestrator import advance_job
        from app.task_engine.worker import TaskWorker

        all_stages = [
            "discover", "sample", "vlm", "refine",
            "synthesize", "rank_dedup", "gif_clip", "materialize",
        ]
        adapters = {s: AdaptivePipelineAdapter(s) for s in all_stages}
        policy = RetryPolicy(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0)
        repo = TaskRepository(connect_task_db(self.db_path), retry_policy=policy)
        worker = TaskWorker(
            repo, "worker-media", adapters,
            retry_policy=policy, lease_seconds=120, heartbeat_seconds=40,
            db_path=str(self.db_path),
        )
        for _ in range(10):
            processed = worker.drain()
            advance_job(repo, job_id)
            if processed == 0:
                break
        else:
            pytest.fail("worker did not reach terminal state in 10 drains")
        repo.conn.close()

    def close(self):
        self.vlm_stub.stop()
        self.llm_stub.stop()


STAGE_ORDER = [
    "discover", "sample", "vlm", "refine",
    "synthesize", "rank_dedup", "gif_clip", "materialize",
]


def _stage_rows(repo: TaskRepository, job_id: str):
    return repo.conn.execute(
        """SELECT s.stage_name, s.status, s.stage_id FROM task_stages s
           JOIN task_videos v ON s.video_id = v.video_id
           WHERE v.job_id=? ORDER BY s.created_at ASC""",
        (job_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# Media acceptance
# ---------------------------------------------------------------------------


def test_three_tools_drive_real_media_chain(tmp_path, monkeypatch):
    harness = _MediaHarness(tmp_path, monkeypatch, vlm_resp=_VLM_RESP)
    try:
        started = harness.start()
        assert started["status"] == "pending"
        job_id = started["data"]["job_id"]
        assert started["data"]["selected_video_count"] == 1

        harness.run_worker(job_id)

        repo = TaskRepository(connect_task_db(harness.db_path))
        rows = _stage_rows(repo, job_id)
        names = [r["stage_name"] for r in rows]
        for expected in STAGE_ORDER:
            assert expected in names, f"stage {expected} missing"
        non_terminal = [r for r in rows if r["status"] != "succeeded"]
        assert not non_terminal, [(r["stage_name"], r["status"]) for r in non_terminal]

        # At least one controlled LLM call (frozen snapshot points at stub).
        assert len(harness.llm_stub.requests) >= 1

        # The published clip is animated WebP and matches the snapshot hash.
        status_view = harness.status(job_id)
        assert status_view["status"] == "ok"
        assert status_view["data"]["job_status"] in ("running", "succeeded")
        assert status_view["data"]["progress"]["job_initialized"] is True

        page = harness.results(job_id)
        assert page["status"] == "ok"
        assert page["data"]["total"] >= 1
        assert page["data"]["results_complete"] is True
        item = page["data"]["items"][0]
        # Opening the same job through a new tool set can restore a verified
        # cursor without keeping any of the result objects in memory.
        from app.agent import AgentMemory
        from app.agent.tool_context import build_context_provider

        store = tmp_path / "agent.sqlite3"
        context = ToolContext(harness.access, SubmissionContext(harness.access, "media-read"))

        def fresh():
            return {t.name: t for t in build_task_tools(
                lambda: connect_task_db(harness.db_path), build_context_provider(context),
                memory=AgentMemory(store))}

        result = fresh()["get_job_results"].invoke({"job_id": job_id, "limit": 1})
        fresh()["get_job_status"].invoke({"job_id": job_id})
        restored = fresh()["recall_jobs"].invoke({})["data"]["jobs"][0]
        assert restored["last_page"] == {
            "offset": 0, "next_offset": result["data"]["next_offset"],
            "result_snapshot_id": page["data"]["result_snapshot_id"],
        }
        assert item["file_path"].encode() not in store.read_bytes()
        from contextlib import closing
        import sqlite3

        with closing(sqlite3.connect(store)) as book, book:
            book.execute("UPDATE job_memory SET snapshot_id='obsolete'")
        assert fresh()["recall_jobs"].invoke({})["data"]["jobs"][0]["last_page"] is None
        gif_path = Path(item["file_path"])
        assert gif_path.exists()
        assert item["integrity"] == "verified"
        assert item["file_available"] is True
        actual_sha = hashlib.sha256(gif_path.read_bytes()).hexdigest()
        assert actual_sha == item["sha256"]
        from PIL import Image

        with Image.open(gif_path) as img:
            assert gif_path.suffix == ".webp" and img.format == "WEBP"
            assert img.n_frames >= 2
            img.seek(img.n_frames - 1)
            img.load()
            assert img.size[0] > 0

        # Durable metadata: delete source, export and work dirs.
        import shutil

        shutil.rmtree(harness.source_dir)
        shutil.rmtree(harness.export_base)
        shutil.rmtree(harness.work_base)

        after = harness.results(job_id)
        assert after["data"]["total"] == page["data"]["total"]
        assert all(i["file_available"] is False for i in after["data"]["items"])
        assert after["data"]["results_complete"] is True
        assert after["operation_id"] == started["operation_id"]
        assert after["data"]["result_snapshot_id"] == page["data"]["result_snapshot_id"]
        repo.conn.close()
    finally:
        harness.close()


def test_legitimate_zero_clip_through_tools(tmp_path, monkeypatch):
    harness = _MediaHarness(tmp_path, monkeypatch, vlm_resp=_VLM_LOW)
    try:
        started = harness.start()
        job_id = started["data"]["job_id"]
        harness.run_worker(job_id)

        repo = TaskRepository(connect_task_db(harness.db_path))
        rows = _stage_rows(repo, job_id)
        mat = [r for r in rows if r["stage_name"] == "materialize"]
        assert mat and mat[0]["status"] == "succeeded"
        assert all(r["status"] in ("succeeded", "pending") or r["stage_name"] != "gif_clip" for r in rows)

        page = harness.results(job_id)
        assert page["data"]["job_status"] == "succeeded"
        assert page["data"]["total"] == 0
        assert page["data"]["results_complete"] is True
        assert page["data"]["issues"] == []
        assert repo.conn.execute(
            "SELECT COUNT(*) FROM task_result_snapshots"
        ).fetchone()[0] >= 1  # the committed zero-clip snapshot
        repo.conn.close()
    finally:
        harness.close()


def test_extract_clip_without_job(tmp_path, monkeypatch):
    from PIL import Image

    harness = _MediaHarness(tmp_path, monkeypatch, vlm_resp=_VLM_RESP)
    try:
        tool = harness._tool_map["extract_clip"]
        args = dict(scope_id=harness.snapshot.scope_id, video="test.mp4", start_s=2, end_s=4)
        for options in ({}, {"format": "gif"}, {"format": "webp", "quality": 90}):
            result = tool.invoke({**args, **options})
            assert result["status"] == "ok", result
            item = result["data"]
            path = Path(item["file_path"])
            assert path.is_relative_to(harness.export_base)
            assert path.stat().st_size == item["size_bytes"]
            with Image.open(path) as image:
                assert image.format == options.get("format", "webp").upper()
                assert item["quality"] == (options.get("quality", 80) if image.format == "WEBP" else None)
                assert image.n_frames == item["frames"] and image.n_frames >= 2
                duration = 0
                for frame in range(image.n_frames):
                    image.seek(frame)
                    image.load()
                    duration += image.info["duration"]
                assert abs(duration - 2000) <= 100
        assert tool.invoke({**args, "end_s": 12})["error"]["code"] == "INVALID_ARGUMENT"
        with connect_task_db(harness.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM task_jobs").fetchone()[0] == 0
    finally:
        harness.close()
