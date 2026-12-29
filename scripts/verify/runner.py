"""Run checks against the same copy of tracked and untracked working files."""
from __future__ import annotations

from collections.abc import Callable
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
import time
from typing import Any
from xml.etree.ElementTree import ParseError

from app.packaging_safety import SafetyError, no_links, sha256, write_json
from scripts.package_exe import REPO, check_tests, run_logged
from scripts.verify.features import targets
from scripts.verify.ui import run_ui

SCOPE = ("app", "scripts", "tests", "configs", "pyproject.toml", "uv.lock", "build_exe.spec",
         "requirements.txt", ".agents/skills/verify-gifagent", "AGENTS.md")
EXIT = {"PASS": 0, "FAIL": 1, "BLOCKED": 2}


class Blocked(Exception):
    """A prerequisite or a stable source snapshot is missing."""


def snapshot(repo: Path, copy_to: Path | None = None) -> dict[str, str]:
    raw = subprocess.check_output([
        "git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SCOPE,
    ], cwd=repo, timeout=60)
    files: dict[str, str] = {}
    for name in sorted(set(raw.decode().split("\0")) - {""}):
        path = repo / name
        if (not path.is_relative_to(repo) or ".." in Path(name).parts
                or path.is_relative_to(repo / "app/data")):
            raise Blocked(f"Unexpected source path: {name}")
        if not path.exists() and not path.is_symlink():
            continue  # A tracked file deleted in the working tree.
        if not path.is_file() or path.resolve() != path or path.is_symlink():
            raise Blocked(f"Expected a regular source file: {name}")
        files[name] = sha256(path)
        if copy_to is not None:
            target = copy_to / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            if sha256(target) != files[name]:
                raise Blocked(f"Source changed during copy: {name}")
    for required in ("app/main.py", "scripts/check_offline.py", "pyproject.toml", "tests/conftest.py"):
        if required not in files:
            raise Blocked(f"Missing {required}. Run from a Git checkout of GifAgent.")
    return files


def doctor(mode: str) -> dict[str, str]:
    details = {"python": sys.executable, "version": sys.version.split()[0]}
    needs_browser = mode in ("ui", "full", "doctor")
    modules = ["yaml", "fastapi", "gradio", "PIL", "httpx", "numpy", "faiss", "cv2"]
    if mode != "ui":
        modules += ["pytest", "hypothesis", "respx"]
    if mode in ("full", "doctor"):
        modules += ["mypy", "langchain_core", "moviepy"]
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    if missing:
        raise Blocked(f"Missing Python modules in {sys.executable}: {', '.join(missing)}")
    for tool in ("git", "ffmpeg", "ffprobe") if needs_browser else ("git",):
        found = shutil.which(tool)
        if not found:
            raise Blocked(f"Missing {tool} on PATH")
        details[tool] = found
    if needs_browser:
        try:
            probe = subprocess.run(
                ["node", "scripts/verify/browser.cjs", "--doctor"], cwd=REPO,
                capture_output=True, timeout=45, text=True, errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Blocked(f"Cannot run browser preflight: {exc}") from exc
        if probe.returncode:
            raise Blocked("Need Node, playwright-core and Chromium or Edge/Chrome. "
                          + probe.stderr[:400])
        details["browser"] = probe.stdout.strip()
    return details


def offline(
    source: Path, root: Path, selected: list[str], env: dict[str, str],
) -> dict[str, int | list[str]]:
    code = run_logged(
        [sys.executable, "-B", "-X", "utf8", "-m", "scripts.check_offline", *selected],
        source, root / "offline.log", env, timeout=1950,
    )
    runs = list((source / "scratch").glob("offline_*"))
    if len(runs) != 1:
        raise RuntimeError("Missing unique test report. See offline.log")
    for name in ("summary.json", "tests.log", "tests.xml", "blocked.log"):
        if (runs[0] / name).is_file():
            shutil.copyfile(runs[0] / name, root / name)
    summary = json.loads((root / "summary.json").read_text(encoding="utf-8"))
    if code or not summary.get("ok") or not summary.get("cases") or summary.get("blocked") != 0:
        raise RuntimeError("Offline regression failed. See tests.log, tests.xml and blocked.log")
    observed = check_tests(code, root / "tests.xml")
    if ((root / "blocked.log").stat().st_size or not (root / "tests.log").is_file()
            or any(summary.get(k) != v for k, v in observed.items())):
        raise RuntimeError("Test evidence does not match summary.json")
    if observed["skipped"]:
        raise Blocked(f"{observed['skipped']} skipped tests. See tests.xml")
    return observed


def typecheck(source: Path, root: Path, env: dict[str, str]) -> None:
    if importlib.util.find_spec("mypy") is None:
        raise Blocked(f"Missing mypy in {sys.executable}")
    if run_logged([sys.executable, "-B", "-m", "mypy"], source, root / "mypy.log", env, timeout=600):
        raise RuntimeError("Type checking failed. See mypy.log")


def run_step(
    report: dict[str, Any], name: str, action: Callable[[], dict[str, Any] | None],
) -> None:
    print(f"Running {name}", flush=True)
    start = time.monotonic()
    result: dict[str, Any] = {"status": "PASS"}
    try:
        detail = action()
        if detail:
            result["details"] = detail
    except Blocked as exc:
        result.update(status="BLOCKED", reason=str(exc))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, ParseError) as exc:
        result.update(status="FAIL", reason=f"{type(exc).__name__}: {exc}")
    result["seconds"] = round(time.monotonic() - start, 3)
    report["steps"][name] = result
    print(f"{name} {result}", flush=True)


def verdict(steps: dict[str, Any]) -> str:
    statuses = {s["status"] for s in steps.values()}
    if "FAIL" in statuses:
        return "FAIL"
    return "PASS" if statuses == {"PASS"} else "BLOCKED"


def verify(mode: str, areas: list[str]) -> int:
    scratch = no_links(REPO / "scratch")
    scratch.mkdir(exist_ok=True)
    root = Path(mkdtemp(dir=scratch, prefix="verify_"))
    print(f"Evidence: {root}", flush=True)
    report: dict[str, Any] = {"mode": mode, "features": areas, "steps": {}, "status": "BLOCKED"}
    try:
        report["environment"] = doctor(mode if mode != "full" else "check")
        report["head"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO, timeout=10, text=True,
        ).strip()
        with TemporaryDirectory(dir=root, prefix="src-") as directory:
            source = Path(directory)
            files = snapshot(REPO, source)
            write_json(root / "files.json", files)
            report["source_sha256"] = hashlib.sha256(
                json.dumps(files, sort_keys=True).encode()
            ).hexdigest()
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
            env.pop("PYTHONPATH", None)
            if mode in ("check", "full"):
                selected = targets(source, areas) if mode == "check" else []
                report["targets"] = selected or ["tests/"]
                run_step(report, "tests", lambda: offline(source, root, selected, env))
            if mode == "full":
                run_step(report, "mypy", lambda: typecheck(source, root, env))
            if mode in ("full", "ui"):
                def browser() -> None:
                    if mode == "full":
                        report["environment"].update(doctor("ui"))
                    run_ui(root / "ui", source)
                run_step(report, "browser", browser)

            def integrity() -> None:
                if any(not (source / n).is_file() or sha256(source / n) != h for n, h in files.items()):
                    raise RuntimeError("A check modified its source copy")
                if snapshot(REPO) != files:
                    raise Blocked("The working tree changed. Repeat on the new source.")
            run_step(report, "integrity", integrity)
        report["status"] = verdict(report["steps"])
    except (Blocked, SafetyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        report["reason"] = str(exc)
        print(f"BLOCKED {exc}")
    write_json(root / "report.json", report)
    print(f"{report['status']} {root / 'report.json'}")
    return EXIT[report["status"]]
