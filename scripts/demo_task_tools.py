"""Isolated demo of the three LangChain task tools.

Everything lives in an explicit temporary root: the task database, the
source video, the work directory and the export directory.  The demo
registers a scope, builds the real LangChain tools, submits a job
through ``start_collection``, drives the real ``TaskWorker`` against the
isolated database and queries status/results through the tools.

Usage::

    python scripts/demo_task_tools.py --synthetic
    python scripts/demo_task_tools.py --synthetic --work-root C:\\temp\\demo --keep

Requires FFmpeg for the synthetic video.  The demo never touches the
production task queue, library database or desktop export destination.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.agent.tool_context import ToolContext  # noqa: E402
from app.task_engine.execution_models import (  # noqa: E402
    AccessContext,
    ScopeSnapshot,
    SubmissionContext,
)
from app.task_engine.execution_scopes import register_scope  # noqa: E402
from app.task_engine.repository import TaskRepository  # noqa: E402
from app.task_engine.schema import connect_task_db  # noqa: E402

NAMESPACE = "demo-ns"
SCOPE_ID = "scope-demo"


def _create_synthetic_video(target: Path, duration: float = 8.0) -> Path:
    """Generate a small deterministic test video with real FFmpeg."""
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            f"testsrc=d={duration}:r=10:s=128x128",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-t", str(duration), str(target),
        ],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0 or not target.exists():
        raise SystemExit(
            "FFmpeg is required for the synthetic demo video and was not "
            f"available: {result.stderr[:300]}"
        )
    return target


def _start_controlled_stubs() -> tuple[object, object, str, str]:
    """Start deterministic localhost VLM/LLM stubs for --synthetic mode.

    The demo never contacts real models; these stubs freeze the same
    controlled responses used by the media acceptance tests so the full
    chain can complete anywhere FFmpeg exists.
    """
    import json
    import threading
    from http.server import BaseHTTPRequestHandler
    from scripts.verify.loopback import http_stub

    vlm_payload = {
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
    llm_payload = {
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

    class _Stub:
        def __init__(self, payload: dict):
            self.payload = payload
            self.requests: list[str] = []
            stub = self

            class _Handler(BaseHTTPRequestHandler):
                def _handle(self):
                    # Drain the request body before replying, including image payloads.
                    self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    stub.requests.append(self.path)
                    body = json.dumps(stub.payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self):
                    self._handle()

                def do_GET(self):
                    self._handle()

                def log_message(self, *args):
                    pass

            self._server = http_stub(_Handler)
            self.port = self._server.server_port
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

        def start(self):
            self._thread.start()

        def stop(self):
            self._server.shutdown()
            self._server.server_close()

    vlm_stub = _Stub(vlm_payload)
    llm_stub = _Stub(llm_payload)
    vlm_stub.start()
    llm_stub.start()
    return vlm_stub, llm_stub, f"http://127.0.0.1:{vlm_stub.port}", f"http://127.0.0.1:{llm_stub.port}"


def _demo_config(work_base: Path, export_base: Path, vlm_base_url: str, llm_base_url: str) -> dict:
    """Freeze the synthetic job independently of installed optional models."""
    return {
        "task_work_dir": str(work_base),
        "export_base_dir": str(export_base),
        "vlm": {
            "provider": "ollama",
            "model": os.environ.get("DEMO_VLM_MODEL", "demo-vlm"),
            "base_url": vlm_base_url,
            "manage_lifecycle": False,
            "launch_mode": "none",
        },
        "adaptive": {
            "sampling_mode": "timed",
            "ranking_mode": "base",
            "sample_interval": 2,
            "max_duration": 20,
            "worthiness_threshold": 0.5,
            "merge_gap": 2,
            "merge_score_threshold": 0.55,
            "output_ratio": 1.0,
            "max_output": 30,
            "min_duration": 2.0,
            "clear_output_dir": False,
            "potplayer_pbf_enabled": True,
            # The controlled stub answers in the legacy full-schema format.
            "score_schema_mode": "legacy",
            "refine_threshold": 0.6,
            "refine_radius": 1,
            "refine_interval": 1,
            "gif_fps": 25,
            "gif_max_width": 720,
            "embedding_dedup_enabled": False,
            "temporal_dedup_enabled": True,
            "temporal_dedup_min_gap_s": 12,
            "vlm_temperature": 0.65,
            "vlm_top_p": 0.95,
            "vlm_top_k": 60,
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
        },
        "preference_memory": {"enabled": False},
        "models": {},
        "database": {"path": ":memory:"},
        "video_paths": [],
        "llm": {
            "provider": "openai_compatible",
            "model": os.environ.get("DEMO_LLM_MODEL", "demo-llm"),
            "base_url": llm_base_url,
            "api_key_env": "DEMO_LLM_API_KEY",
            "temperature": 0.3,
            "max_tokens": 256,
            "timeout_s": 10,
        },
    }


def _drain_worker(db_path: Path, job_id: str, max_rounds: int = 10) -> int:
    """Drive the real TaskWorker over the isolated database."""
    from app.task_engine.adaptive_adapter import AdaptivePipelineAdapter
    from app.task_engine.models import RetryPolicy
    from app.task_engine.orchestrator import advance_job
    from app.task_engine.worker import TaskWorker

    all_stages = [
        "discover", "sample", "vlm", "refine",
        "synthesize", "rank_dedup", "gif_clip", "materialize",
    ]
    adapters = {s: AdaptivePipelineAdapter(s) for s in all_stages}
    policy = RetryPolicy(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0)
    repo = TaskRepository(connect_task_db(db_path), retry_policy=policy)
    worker = TaskWorker(
        repo, "demo-worker", adapters,
        retry_policy=policy, lease_seconds=120, heartbeat_seconds=40,
        db_path=str(db_path),
    )
    processed_total = 0
    for _ in range(max_rounds):
        processed = worker.drain()
        advance_job(repo, job_id)
        processed_total += processed
        if processed == 0:
            break
    repo.conn.close()
    return processed_total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--synthetic", action="store_true", required=True,
        help="run the fully isolated demo (explicit opt-in)",
    )
    parser.add_argument(
        "--work-root", type=Path, default=None,
        help="new or empty directory for the isolated demo",
    )
    parser.add_argument("--keep", action="store_true", help="keep the demo root")
    parser.add_argument(
        "--vlm-base-url", default="http://127.0.0.1:11434",
        help="VLM endpoint frozen into the demo job snapshot",
    )
    parser.add_argument(
        "--llm-base-url", default="http://127.0.0.1:0",
        help="LLM endpoint frozen into the demo job snapshot",
    )
    parser.add_argument(
        "--real-endpoints", action="store_true",
        help="use --vlm-base-url/--llm-base-url directly instead of the "
        "built-in controlled stubs",
    )
    parser.add_argument(
        "--no-cleanup-media", action="store_true",
        help="skip the post-query durability deletion (for debugging)",
    )
    args = parser.parse_args()

    try:
        from langchain_core.tools import StructuredTool  # noqa: F401
    except ImportError:
        print("This demo requires langchain-core: uv sync --group agent")
        return 2

    tmp_root: tempfile.TemporaryDirectory[str] | None = None
    if args.work_root is not None:
        root = args.work_root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        if any(root.iterdir()):
            parser.error("--work-root must be a new or empty directory")
    elif args.keep:
        root = Path(tempfile.mkdtemp(prefix="gifagent-demo-"))
    else:
        tmp_root = tempfile.TemporaryDirectory(prefix="gifagent-demo-")
        root = Path(tmp_root.name)

    db_path = root / "task_state.db"
    source_dir = root / "src"
    work_base = root / "task_work"
    export_base = root / "exports"
    source_dir.mkdir(parents=True, exist_ok=True)

    # Isolation: point the runtime at the demo database only.
    os.environ["GIFAGENT_TASK_DB"] = str(db_path)
    os.environ["GIFAGENT_LIBRARY_DB"] = str(root / "library.db")
    # Publishing and reading a task snapshot does not require a library
    # embedding. Keep the demo independent of any host Ollama setup.
    os.environ["GIFAGENT_LIBRARY_INGEST"] = "0"

    # Never trigger the real desktop export sync from the demo.
    import app.task_engine.orchestrator as orch

    orch.request_background_sync = lambda: None  # type: ignore[method-assign]

    print(f"[demo] isolated root: {root}")
    video = _create_synthetic_video(source_dir / "demo.mp4")
    print(f"[demo] synthetic video: {video}")

    vlm_stub = llm_stub = None
    if args.real_endpoints:
        vlm_base_url, llm_base_url = args.vlm_base_url, args.llm_base_url
        print(f"[demo] using host-provided endpoints (no stubs)")
    else:
        # Do not pass a host credential to the local fixture.
        os.environ["DEMO_LLM_API_KEY"] = "isolated-demo-placeholder"
        vlm_stub, llm_stub, vlm_base_url, llm_base_url = _start_controlled_stubs()
        print(
            "[demo] controlled VLM/LLM stubs started (no real models or "
            "external network)"
        )

    repo = TaskRepository(connect_task_db(db_path))
    snapshot = register_scope(
        repo,
        ScopeSnapshot(
            namespace=NAMESPACE,
            scope_id=SCOPE_ID,
            scope_revision=1,
            directory=str(source_dir),
            video_paths=(str(video),),
            extensions=(".mp4",),
            base_config=_demo_config(work_base, export_base, vlm_base_url, llm_base_url),
            max_output_per_video=30,
        ),
    )
    repo.conn.close()
    print(f"[demo] scope registered: {snapshot.scope_id} r{snapshot.scope_revision}")

    from app.agent.task_tools import build_task_tools

    access = AccessContext(
        namespace=NAMESPACE, allowed_scope_ids=frozenset({SCOPE_ID})
    )

    def _provider(tool_input):
        # Trusted host context: fixed for this demo run; a real host
        # derives it per call from its RunnableConfig/container and never
        # from model arguments.
        return ToolContext(
            access=access,
            submission=SubmissionContext(access=access, request_key="rk-demo"),
        )

    tools = build_task_tools(lambda: connect_task_db(db_path), _provider)
    by_name = {tool.name: tool for tool in tools}
    print(f"[demo] tools: {', '.join(sorted(by_name))}")

    started = by_name["start_collection"].invoke({"scope_id": SCOPE_ID})
    if started.get("status") != "pending":
        print(f"[demo] start_collection error: {started.get('error')}")
        return 1
    job_id = started["data"]["job_id"]
    print(f"[demo] start_collection: job_id={job_id} operation_id={started['operation_id']}")
    print(
        "[demo] selected videos: "
        f"{started['data']['selected_video_count']}"
    )

    processed = _drain_worker(db_path, job_id)
    print(f"[demo] worker processed stage runs: {processed}")
    if vlm_stub is not None:
        print(f"[demo] controlled stub requests: vlm={len(vlm_stub.requests)} llm={len(llm_stub.requests)}")

    view = by_name["get_job_status"].invoke({"job_id": job_id})
    data = view["data"]
    print(f"[demo] status: {data['job_status']} progress={data['progress']}")
    print(f"[demo] stage counts: {data['stage_status_counts']}")

    page = by_name["get_job_results"].invoke({"job_id": job_id})
    pdata = page["data"]
    print(
        f"[demo] results: total={pdata['total']} complete={pdata['results_complete']}"
        f" snapshot={pdata['result_snapshot_id'][:12]}..."
    )
    for item in pdata["items"]:
        print(
            f"[demo]   clip={item['clip_id'][:12]}... file_available="
            f"{item['file_available']} integrity={item['integrity']}"
        )
    if pdata["issues"]:
        print(f"[demo] issues: {pdata['issues']}")

    # Demonstrate durable metadata: delete the demo media directories and
    # query again.
    if args.no_cleanup_media:
        print("[demo] durability deletion skipped (--no-cleanup-media)")
    else:
        shutil.rmtree(source_dir, ignore_errors=True)
        shutil.rmtree(export_base, ignore_errors=True)
        shutil.rmtree(work_base, ignore_errors=True)
    after = by_name["get_job_results"].invoke({"job_id": job_id})
    adata = after["data"]
    print(
        "[demo] second query: "
        f"total={adata['total']} operation_id={after['operation_id']}"
        f" available={sum(i['file_available'] is True for i in adata['items'])}"
    )

    exit_code = 0
    if adata["job_status"] not in ("succeeded",):
        print(f"[demo] job did not reach succeeded (status={adata['job_status']})")
        exit_code = 1
    if vlm_stub is not None:
        if (not vlm_stub.requests or not llm_stub.requests or not pdata["results_complete"]
                or not pdata["items"] or pdata["issues"]
                or not all(i["file_available"] and i["integrity"] == "verified" for i in pdata["items"])
                or adata["result_snapshot_id"] != pdata["result_snapshot_id"]
                or adata["total"] != pdata["total"]
                or any(i["file_available"] != args.no_cleanup_media for i in adata["items"])):
            print("[demo] synthetic result verification failed")
            exit_code = 1
        vlm_stub.stop()
    if llm_stub is not None:
        llm_stub.stop()
    if tmp_root is not None and not args.keep:
        tmp_root.cleanup()
        print("[demo] temporary root removed")
    else:
        print(f"[demo] kept root: {root}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
