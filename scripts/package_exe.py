#!/usr/bin/env python3
"""One supported packaging entrance. No skip-backup/skip-check switches."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import yaml
from app.packaging_safety import (
    SafetyError, ProgramSwap, backup_gifs, no_links,
    sha256, tree_digest, verify_backup, write_json,
)
from app.runtime_lock import RuntimeLock


class PackagingPaths(TypedDict):
    gif_roots: list[str]
    database_paths: list[str]
    installed: str


def discover(repo: Path) -> PackagingPaths:
    """Locate final GIF outputs and database lock locations without scanning user data."""
    repo = no_links(repo)
    installed = no_links(repo / "dist/GifAgentUI")
    roots = {Path.home() / "Desktop/entertainment/favorite_gifs"}
    dbs = set()

    def configured(base: Path, value: str) -> Path:
        return Path(os.path.abspath(base / os.path.expandvars(os.path.expanduser(value))))

    for base in (repo, installed):
        cfg_path = base / "configs/models.yaml"
        cfg = (yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}) if cfg_path.exists() else {}
        if not isinstance(cfg, dict):
            raise SafetyError(f"Invalid config mapping: {cfg_path}")
        roots.add(base / "data/exports")
        for value in (cfg.get("export_base_dir"), (cfg.get("paths") or {}).get("exports_dir")):
            if value:
                roots.add(configured(base, value))
        dbs.update([base / "data/library.db", base / "data/task_state.db"])
        for value in ((cfg.get("database") or {}).get("path"), (cfg.get("task_engine") or {}).get("db_path")):
            if value:
                dbs.add(configured(base, value))
    for key in ("GIFAGENT_CONFIG", "GIFAGENT_TASK_DB", "GIFAGENT_LIBRARY_DB",
                "GIFAGENT_ADAPTIVE_SOURCE_ROOT", "GIFAGENT_FAVORITE_GIF_DEST", "GIFAGENT_PBF_DEST"):
        if os.environ.get(key):
            # Ambiguous inherited overrides must not silently narrow the backup.
            raise SafetyError(f"Unset runtime override before packaging: {key}")
    return {"gif_roots": sorted(map(str, roots)), "database_paths": sorted(map(str, dbs)),
            "installed": str(installed)}


def source_snapshot(repo: Path) -> dict[str, str | None]:
    output = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=repo)
    paths = set(output.decode("utf-8").split("\0"))
    selected = {}
    for name in sorted(paths):
        if name and (name.startswith(("app/", "scripts/", "tests/", "configs/"))
                     or name in {"build_exe.spec", "pyproject.toml", "uv.lock"}):
            path = repo / name
            selected[name] = sha256(path) if path.is_file() else None
    return selected


def running_processes(repo: Path) -> list[dict[str, int | str]]:
    if os.name != "nt":
        raise SafetyError("EXE packaging requires Windows")
    command = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); Get-CimInstance Win32_Process | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                            capture_output=True, encoding="utf-8", timeout=30)
    if result.returncode or not result.stdout.strip():
        raise SafetyError("Unable to inspect running processes")
    processes = json.loads(result.stdout)
    if isinstance(processes, dict):
        processes = [processes]
    found = []
    for process in processes:
        name = (process.get("Name") or "").lower()
        commandline = (process.get("CommandLine") or "").lower()
        if process["ProcessId"] == os.getpid():
            continue
        if name == "gifagentui.exe" or (name in {"python.exe", "pythonw.exe"} and any(
            token in commandline for token in ("task_worker.py", "run_learning_worker.py", "app.ui.launcher",
                                               "app/ui/launcher.py", "app\\ui\\launcher.py", "uvicorn app.main"))):
            found.append({"pid": process["ProcessId"], "name": name})
    return found


def isolated_environment(root: Path) -> tuple[Path, dict[str, str]]:
    root = no_links(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "configs").mkdir(exist_ok=True)
    (root / "data").mkdir(exist_ok=True)
    cfg = {"database": {"path": str(root / "data/library.db")}, "video_paths": [],
           "task_work_dir": str(root / "task_work"), "export_base_dir": str(root / "exports"),
           "paths": {"faiss_dir": str(root / "data/faiss"), "exports_dir": str(root / "exports"),
                     "frames_dir": str(root / "data/frames"), "thumbs_dir": str(root / "data/thumbs")},
           "preference_memory": {"enabled": False}, "candidate_capture": {"enabled": False},
           "curve_learning": {"enabled": False}, "task_engine": {"enabled": False},
           "continuity_gate": {"curve_preference": {"enabled": False, "mode": "off"}}}
    path = root / "configs/models.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    env = os.environ.copy()
    # A developer's local -k/-m filter must not silently narrow a release run.
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    for key in list(env):
        if key.endswith(("API_KEY", "ACCESS_TOKEN")) or key.startswith("GIFAGENT_"):
            env.pop(key)
    env.update({"RELEASE_SMOKE_ROOT": str(root), "GIFAGENT_SCRIPT_RUNTIME": str(root),
                "GIFAGENT_QUALITY_DB": str(root / "data/quality_lab.db"),
                "GIFAGENT_LIGHTHOUSE_CACHE": str(root / "lighthouse"),
                "GRADIO_TEMP_DIR": str(root / "gradio"),
                "GIFAGENT_CONFIG": str(path), "GIFAGENT_TASK_DB": str(root / "data/task_state.db"),
                "GIFAGENT_LIBRARY_DB": str(root / "data/library.db"), "GIFAGENT_LIBRARY_INGEST": "0",
                "GRADIO_ANALYTICS_ENABLED": "False", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                "GIFAGENT_ADAPTIVE_SOURCE_ROOT": str(root / "exports"),
                "GIFAGENT_FAVORITE_GIF_DEST": str(root / "favorites"),
                "GIFAGENT_PBF_DEST": str(root / "bookmarks")})
    return path, env


def run_logged(
    command: Sequence[str], cwd: Path, log: Path, env: Mapping[str, str] | None = None,
    timeout: float = 1800,
) -> int:
    print(f"Running: {log.name}", flush=True)
    with log.open("wb") as output:
        result = subprocess.run(command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT,
                                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result.returncode


def check_tests(code: int, report: Path) -> dict[str, int | list[str]]:
    suites = ET.parse(report).getroot()
    cases = list(suites.iter("testcase"))
    if code or not cases or any(c.find("failure") is not None or c.find("error") is not None for c in cases):
        raise SafetyError("Test gate failed; inspect tests.log and tests.xml")
    skipped = sum(c.find("skipped") is not None for c in cases)
    if skipped == len(cases):
        raise SafetyError("Test gate failed; all cases were skipped")
    return {"cases": len(cases), "known_failures": [], "skipped": skipped}


def smoke(exe: Path, work: Path, label: str, repo: Path) -> None:
    reports = {}
    for kind in ("ui", "tasks"):
        root = work / f"{label}_{kind}"
        if root.exists():
            raise SafetyError("Smoke destination already exists")
        _, env = isolated_environment(root)
        code = run_logged([str(exe), "--run-script", str(repo / f"scripts/packaging_smoke_{kind}.py")],
                          root, root / "run.log", env, 360)
        if code:
            raise SafetyError(f"{label} {kind} smoke failed; see {root / 'run.log'}")
        report = json.loads((root / ("smoke_result.json" if kind == "ui" else "evidence.json")).read_text(encoding="utf-8"))
        if not report.get("frozen"):
            raise SafetyError("Smoke did not run frozen")
        if kind == "ui":
            valid = report.get("result") == "passed" and report.get("loaded_gifs") == 125
        else:
            valid = (report["status"]["data"]["job_status"] == "succeeded"
                     and report["status"]["data"]["stage_status_counts"] == {"succeeded": 8}
                     and report["results"]["data"]["results_complete"]
                     and len(report["decoded_webps"]) == 1
                     and "FAILED:" not in (root / "run.log").read_text(encoding="utf-8", errors="replace"))
        if not valid:
            raise SafetyError(f"{label} {kind} smoke assertions failed")
        reports[kind] = report
    write_json(work / f"{label}_smoke.json", reports)


def package_manifest(staged: Path, source: dict[str, str | None], repo: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader  # type: ignore[import-untyped]
    pyz = CArchiveReader(str(staged / "GifAgentUI.exe")).open_embedded_archive("PYZ.pyz")
    modules = ["app.task_engine.repository", "app.agent.task_tools", "langchain_core.tools.structured",
               "app.pipeline.stages.gif_clip", "app.runtime_lock", "app.routers.clip_edits",
               "app.routers.favorite_search", "app.services.favorite_search_quality"]
    if not all(name in pyz.toc for name in modules) or not (staged / "_internal/cv2/cv2.pyd").is_file():
        raise SafetyError("Required packaged modules/OpenCV missing")
    result = {"git_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(),
              "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)),
              "python_version": sys.version, "created_at": datetime.now(timezone.utc).isoformat(),
              "maintenance_protocol": 1, "embedded_modules": modules, "source_sha256": source,
              "files": {name: tree_digest(staged / name) for name in ("GifAgentUI.exe", "_internal")}}
    write_json(staged / "version_manifest.json", result)


def locks_for(repo: Path, details: PackagingPaths) -> list[str]:
    roots = {str(repo), details["installed"]}
    roots.update(str(Path(p).resolve().parent) for p in details["database_paths"])
    return sorted(roots)


def write_report(release: Path, report: dict[str, Any]) -> None:
    write_json(release / "report.json", report)
    lines = ["# Packaging report", "", f"Status: {report['status']}",
             f"Release: {release.name}", f"Backup: {report.get('backup', 'not completed')}",
             "", "See report.json and individual command logs for verification evidence.",
             "Program rollback does not restore or overwrite user data."]
    if report.get("error"):
        lines += ["", "Failure: " + report["error"]]
    (release / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def release_package(repo: Path, details: PackagingPaths) -> None:
    if sys.version_info < (3, 12):
        raise SafetyError("Packaging requires Python >= 3.12 (junction handling)")
    for module in ("PyInstaller", "pytest", "mypy", "langchain_core"):
        if importlib.util.find_spec(module) is None:
            raise SafetyError(f"Missing build dependency: {module}")
    if not shutil.which("ffmpeg"):
        raise SafetyError("ffmpeg is required for frozen export verification")
    pending = list((repo / ".packaging/releases").glob("*/transaction.json"))
    for path in pending:
        if json.loads(path.read_text(encoding="utf-8"))["state"] not in {"complete", "rolled_back"}:
            raise SafetyError(f"Unfinished installation: use --recover {path.parent.name}")
    if running_processes(repo):
        raise SafetyError("Close GifAgent UI and workers before packaging")
    release_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    release = no_links(repo / ".packaging/releases" / release_id)
    backup = no_links(repo / ".packaging/backups" / release_id)
    work = no_links(repo / "build/packaging" / release_id)
    installed = Path(details["installed"])
    staged = work / "package/GifAgentUI"
    release.mkdir(parents=True)
    work.mkdir(parents=True)
    report = {"status": "started", "release_id": release_id, "protection": details}
    write_report(release, report)
    swap = ProgramSwap(installed, staged, release)
    with ExitStack() as stack:
        try:
            for root in locks_for(repo, details):
                stack.enter_context(RuntimeLock(Path(root), exclusive=True))
            print("Backing up exported GIFs...", flush=True)
            snapshot = backup_gifs(details["gif_roots"], backup)
            report["backup"] = str(backup)
            report["gif_backup"] = {"count": len(snapshot["files"]),
                                    "bytes": sum(f["size"] for f in snapshot["files"])}
            print(f"GIF backup complete: {report['gif_backup']}", flush=True)
            source = source_snapshot(repo)
            write_json(release / "source.json", source)
            _, env = isolated_environment(work / "checks")
            code = run_logged([sys.executable, "-m", "pytest", "tests/", "-q", f"--junitxml={work / 'tests.xml'}"],
                              repo, work / "tests.log", env)
            report["tests"] = check_tests(code, work / "tests.xml")
            for command, label in (([sys.executable, "-m", "mypy", "app/services"], "mypy"),
                                   (["git", "diff", "--check"], "diff-check")):
                if run_logged(command, repo, work / f"{label}.log", env):
                    raise SafetyError(f"{label} gate failed")
            if source_snapshot(repo) != source:
                raise SafetyError("Source changed during checks")
            if shutil.disk_usage(work).free < 4 * 1024 ** 3:
                raise SafetyError("Insufficient build space (minimum 4 GiB)")
            if run_logged([sys.executable, "-m", "PyInstaller", "build_exe.spec", "--noconfirm", "--clean",
                           "--distpath", str(work / "package"), "--workpath", str(work / "work")],
                          repo, work / "build.log", env, 3600):
                raise SafetyError("Build failed")
            if source_snapshot(repo) != source:
                raise SafetyError("Source changed during build")
            package_manifest(staged, source, repo)
            smoke(staged / "GifAgentUI.exe", work, "staged", repo)
            if running_processes(repo):
                raise SafetyError("Runtime started during build; refusing installation")
            swap.install()
            smoke(installed / "GifAgentUI.exe", work, "installed", repo)
            swap.commit()
            report.update(status="complete", program_sha256=sha256(installed / "GifAgentUI.exe"), evidence=str(work))
        except BaseException as exc:
            report.update(status="failed", error=f"{type(exc).__name__}: {exc}", evidence=str(work))
            if swap.journal.exists():
                try:
                    swap.rollback()
                    report["program_rollback"] = "completed"
                except BaseException as recovery_error:
                    report["program_rollback"] = f"Needs --recover {release_id}: {recovery_error}"
            raise
        finally:
            write_report(release, report)
            print(f"Report: {release / 'report.md'}", flush=True)


def recover(repo: Path, release_id: str, rollback: bool) -> None:
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{8}", release_id):
        raise SafetyError("Invalid release ID")
    release = no_links(repo / ".packaging/releases" / release_id)
    record = json.loads((release / "transaction.json").read_text(encoding="utf-8"))
    if not rollback and record["state"] == "complete":
        raise SafetyError("Completed release: use --rollback for an explicit rollback")
    details = discover(repo)
    with ExitStack() as stack:
        for root in locks_for(repo, details):
            stack.enter_context(RuntimeLock(Path(root), exclusive=True))
        if running_processes(repo):
            raise SafetyError("Close runtime before recovery")
        expected_staged = repo / "build/packaging" / release_id / "package/GifAgentUI"
        if record["staged"] != str(expected_staged) or record["installed"] != details["installed"]:
            raise SafetyError("Unexpected recovery paths")
        ProgramSwap(Path(details["installed"]), expected_staged, release).rollback()
    print("Old program restored; user data was not overwritten.")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Read-only preflight (no backup/build/install)")
    group.add_argument("--recover", metavar="RELEASE_ID", help="Recover an interrupted program installation")
    group.add_argument("--rollback", metavar="RELEASE_ID", help="Restore the old program; keep current user data")
    group.add_argument("--verify-backup", metavar="RELEASE_ID", help="Verify saved GIF copies or a legacy full backup")
    args = parser.parse_args(argv)
    try:
        if args.verify_backup:
            if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{8}", args.verify_backup):
                raise SafetyError("Invalid release ID")
            verify_backup(no_links(REPO / ".packaging/backups" / args.verify_backup))
            print("Backup verified.")
        elif args.recover or args.rollback:
            recover(REPO, args.recover or args.rollback, bool(args.rollback))
        else:
            details = discover(REPO)
            if args.check:
                print(json.dumps({**details, "running": running_processes(REPO),
                                  "free_bytes": shutil.disk_usage(REPO).free,
                                  "note": "Read-only preflight. Only GIF files in gif_roots are backed up."},
                                 ensure_ascii=False, indent=2))
            else:
                release_package(REPO, details)
        return 0
    except (SafetyError, RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Packaging stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
