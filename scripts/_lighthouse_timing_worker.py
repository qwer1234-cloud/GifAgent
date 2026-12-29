"""Private CPU probe, launched once per attempt in a disposable working directory.

The production worker and its cache revision stay untouched. This file runs under
the Lighthouse interpreter, so only the standard library and worker are imported.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stdout
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
from typing import Any, TypeVar
from unittest.mock import patch

# The standalone interpreter has only the scripts directory on its search path.
worker = import_module(".lighthouse_worker", __package__) if __package__ else import_module("lighthouse_worker")
T = TypeVar("T")


class SyntheticPredictor:
    """A stable function of the actual transcoded chunk, with no model or weights."""

    def encode_video(self, path: str) -> bytes:
        return hashlib.sha256(Path(path).read_bytes()).digest()

    def predict(self, query: str, encoded: bytes) -> dict[str, list[list[float]]]:
        return {"pred_relevant_windows": [[1.5, 4.5, encoded[0] / 255], [17, 21, 0.72]]}


def _offline(event: str, args: tuple[Any, ...]) -> None:
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "urllib.Request"}:
        raise RuntimeError("Lighthouse diagnostics require local weights")


def observe(request: dict[str, Any]) -> dict[str, Any]:
    """Time only leaf operations. Keep partial durations when a call raises."""
    synthetic = request["synthetic"]
    if os.environ.get("LIGHTHOUSE_DEVICE") != "cpu":
        raise ValueError("Only the CPU worker can be measured")
    if not synthetic and os.environ.get("RELEASE_SMOKE_ROOT"):
        raise ValueError("Real models are unavailable in offline verification")
    load_model = worker._load_model
    chunks: list[dict[str, Any]] = []
    record: dict[str, Any] = {"chunks": chunks, "load_ns": None, "failure": None}

    def timed(row: dict[str, Any], field: str, operation: Callable[..., T],
              *args: Any, **kwargs: Any) -> T:
        started = perf_counter_ns()
        try:
            return operation(*args, **kwargs)
        except Exception:
            record["failure"] = field.removesuffix("_ns")
            raise
        finally:
            row[field] = perf_counter_ns() - started

    def transcode(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        chunk = {"start_s": float(command[command.index("-ss") + 1]),
                 "length_s": float(command[command.index("-t") + 1]),
                 "ffmpeg_ns": None, "encode_ns": None, "predict_ns": None}
        chunks.append(chunk)
        return timed(chunk, "ffmpeg_ns", subprocess.run, command, **kwargs)

    def load(checkpoint: Path | None, slowfast: Path | None, device: str) -> SimpleNamespace:
        if synthetic:
            model = timed(record, "load_ns", SyntheticPredictor)
        else:
            model = timed(record, "load_ns", load_model, checkpoint, slowfast, device)
        return SimpleNamespace(
            encode_video=lambda path: timed(chunks[-1], "encode_ns", model.encode_video, path),
            predict=lambda query, encoded: timed(chunks[-1], "predict_ns", model.predict, query, encoded),
        )

    # Replace only the worker's references, not subprocess.run or model internals.
    stats: dict[str, Any] = {}
    # _encode_chunk uses a fixed filename and -y. Never pass a caller directory.
    with (TemporaryDirectory(dir=Path.cwd(), prefix="chunks-") as work,
          patch.object(worker, "_load_model", load),
          patch.object(worker, "subprocess", SimpleNamespace(run=transcode))):
        record["ready_ns"] = perf_counter_ns()
        try:
            record["proposals"] = worker.run(
                Path(request["video"]), request["duration"], request["query"],
                None if synthetic else Path(request["checkpoint"]),
                None if synthetic else Path(request["slowfast"]), Path(work), stats=stats,
            )
        except Exception:
            record["failure"] = record["failure"] or "worker"
    record["encoded"] = stats.get("features_encoded")
    return record


def main() -> int:
    sys.addaudithook(_offline)
    # Paths, query, model output and exceptions must never go to the public report.
    request = json.loads(sys.stdin.buffer.read())
    with redirect_stdout(sys.stderr):
        result = observe(request)
    sys.stdout.buffer.write(json.dumps(result, allow_nan=False).encode())
    return int(result["failure"] is not None)


if __name__ == "__main__":
    raise SystemExit(main())
