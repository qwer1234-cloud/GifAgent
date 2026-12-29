"""Run the Gradio/FastAPI proof in a child with its own runtime and audit log."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from scripts.check_offline import configure_guard
from scripts.package_exe import REPO, isolated_environment, run_logged


def run_ui(root: Path, source: Path = REPO) -> None:
    root.mkdir()
    with TemporaryDirectory(prefix="runtime-", dir=root) as temp:
        _drive(root, Path(temp), source)
    for name in ("state.json", "browser.json", "selection.webp", "review-before.png",
                 "review-liked.png", "review-undone.png", "settings-saved.png", "clip-export.png",
                 "today.png", "search.png", "collection.png", "queue-cancel.png", "lab.png",
                 "favorites.png", "clip-preview.png", "memory-protected.png", "memory-open.png",
                 "review-recommended.png", "review-timeline.png", "clip-reloaded.png",
                 "review-favorite.png", "favorite-reference.png"):
        if not (root / name).stat().st_size:
            raise RuntimeError(f"Missing browser evidence: {name}")
    report = json.loads((root / "browser.json").read_text(encoding="utf-8"))
    if report["status"] != "PASS" or report["errors"]:
        raise RuntimeError("Browser reported a failure")


def _drive(root: Path, runtime: Path, source: Path) -> None:
    _, env = isolated_environment(runtime)
    blocked = configure_guard(root, env, source=source)
    env["PYTHONPATH"] += os.pathsep + str(source)
    env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    code = run_logged(
        [sys.executable, "-P", "-B", "-X", "utf8", "-m", "scripts.verify.workbench"],
        runtime, root / "ui.log", env, timeout=300,
    )
    if code or blocked.stat().st_size or not (root / "state.json").is_file():
        raise RuntimeError(f"Browser verification failed. See {root / 'ui.log'} and {blocked}")
