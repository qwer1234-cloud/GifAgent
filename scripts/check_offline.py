"""Run an isolated source regression. Usage: python -m scripts.check_offline [tests/...]"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp
from xml.etree.ElementTree import ParseError

from app.packaging_safety import SafetyError, no_links, write_json
from scripts.package_exe import REPO, check_tests, isolated_environment, run_logged


def configure_guard(root: Path, env: dict[str, str], *, source: Path = REPO) -> Path:
    guard = root / "guard"
    guard.mkdir()
    log = root / "blocked.log"
    log.touch(exist_ok=False)
    code = Path(__file__).with_name("offline_test_guard.py").read_text(encoding="utf-8")
    (guard / "sitecustomize.py").write_text(
        code + f"\ninstall(Path({str(log)!r}), Path({str(source / 'scripts')!r}))\n"
        "OFFLINE_REGRESSION = True\n", encoding="utf-8"
    )
    env.update(PYTHONPATH=str(guard), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               DISABLE_TELEMETRY="1")
    return log


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tests", nargs="*", help="Test files, directories or pytest node IDs")
    args = parser.parse_args()
    for arg in args.tests:
        target = (REPO / arg.split("::", 1)[0]).resolve()
        if arg.startswith("-") or not target.is_relative_to(REPO / "tests") or not target.exists():
            parser.error(f"Expected a test under tests/: {arg}")

    scratch = no_links(REPO / "scratch")
    scratch.mkdir(exist_ok=True)
    root = Path(mkdtemp(prefix=datetime.now().strftime("offline_%Y%m%d_%H%M%S_"), dir=scratch))
    print(f"Report directory: {root}", flush=True)
    _, env = isolated_environment(root / "runtime")
    blocked = configure_guard(root, env)
    report = root / "tests.xml"
    # Refuse to collect tests if Python could not initialize the audit hook.
    entry = ("from sitecustomize import OFFLINE_REGRESSION; "
             "import pytest; raise SystemExit(pytest.main() if OFFLINE_REGRESSION else 2)")
    command = [sys.executable, "-c", entry, *(args.tests or ["tests/"]), "-q", "--tb=short",
               "-W", "error::pytest.PytestUnhandledThreadExceptionWarning",
               "-W", "error::pytest.PytestUnraisableExceptionWarning", f"--junitxml={report}"]
    targets = [arg.split("[", 1)[0] for arg in args.tests]
    summary: dict[str, object] = {"ok": False, "targets": targets or ["tests/"]}
    try:
        code = run_logged(command, REPO, root / "tests.log", env, timeout=1800)
        summary["pytest_exit"] = code
        summary.update(check_tests(code, report))
        summary["ok"] = blocked.stat().st_size == 0
    except (SafetyError, OSError, ParseError, subprocess.TimeoutExpired) as exc:
        summary["error"] = str(exc)
    summary["blocked"] = len(blocked.read_text(encoding="utf-8").splitlines())
    write_json(root / "summary.json", summary)
    print(summary)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
