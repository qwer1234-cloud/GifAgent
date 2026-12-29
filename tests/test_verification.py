"""The local proof command must detect drift, broken behavior and missing evidence."""
import json
from pathlib import Path
import subprocess

import pytest

from scripts.verify import runner
from scripts.verify.__main__ import main
from scripts.verify.features import FEATURES, targets

REPO = Path(__file__).resolve().parents[1]


def test_map_resolves_real_sources_and_collects_once():
    for key in FEATURES:
        selected = targets(REPO, [key])
        assert "tests/test_verification.py" in selected
        assert all((REPO / name).is_file() or any((REPO / name).rglob("test_*.py")) for name in selected)
    paths = targets(REPO, list(FEATURES))
    assert len(paths) == len(set(paths))
    assert "tests/task_engine" in paths
    assert not any(p.startswith("tests/task_engine/") for p in paths)
    assert paths == targets(REPO, list(reversed(FEATURES)))


def test_doctor_reports_missing_lab_dependency_before_full_verification(monkeypatch):
    monkeypatch.setattr(runner.importlib.util, "find_spec", lambda name: None if name == "moviepy" else True)
    with pytest.raises(runner.Blocked, match="moviepy"):
        runner.doctor("doctor")
    assert runner.doctor("check")["python"]


def test_unknown_feature_cannot_silently_run_a_different_selection():
    with pytest.raises(SystemExit) as exc:
        main(["check", "revieew"])
    assert exc.value.code == runner.EXIT["BLOCKED"]


def test_copy_reads_the_working_tree_and_excludes_runtime(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    files = ("app/main.py", "scripts/check_offline.py", "pyproject.toml",
             "tests/conftest.py", "tests/untracked.py")
    for name in files + ("data/library.db", "dist/app.exe"):
        file = repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"fixture")

    def listing(cmd, **kwargs):
        assert "--others" in cmd and "--cached" in cmd and "--exclude-standard" in cmd
        return b"\0".join(n.encode() for n in (*files, "tests/deleted.py"))

    monkeypatch.setattr(subprocess, "check_output", listing)
    dest = tmp_path / "copy"
    initial = runner.snapshot(repo, dest)
    assert set(initial) == set(files)
    assert not (dest / "data").exists() and not (dest / "dist").exists()
    (repo / "tests/untracked.py").write_bytes(b"new")
    assert initial != runner.snapshot(repo)
    assert (dest / "tests/untracked.py").read_bytes() == b"fixture"


@pytest.mark.parametrize("case, expected", [
    ("complete", "PASS"), ("failure", "FAIL"), ("missing", "FAIL"),
    ("blocked", "FAIL"), ("skipped", "BLOCKED"), ("empty", "FAIL"),
    ("discordant", "FAIL"), ("audit", "FAIL"), ("missing_xml", "FAIL"),
])
def test_offline_verdict_requires_evidence(tmp_path, monkeypatch, case, expected):
    source = tmp_path / "src"
    result = source / "scratch/offline_fixture"
    result.mkdir(parents=True)
    if case != "missing":
        (result / "summary.json").write_text(json.dumps({
            "ok": True, "cases": 0 if case == "empty" else 3, "known_failures": [],
            "blocked": int(case == "blocked"), "skipped": int(case == "skipped"),
        }))
    (result / "tests.log").write_text("test output")
    (result / "blocked.log").write_text("access" if case == "audit" else "")
    if case != "missing_xml":
        status = {"skipped": "<skipped/>", "discordant": "<failure/>"}.get(case, "")
        (result / "tests.xml").write_text(
            f"<testsuite><testcase>{status}</testcase><testcase/><testcase/></testsuite>"
        )
    monkeypatch.setattr(runner, "run_logged", lambda *args, **kwargs: int(case == "failure"))
    report = {"steps": {}}
    runner.run_step(report, "tests", lambda: runner.offline(source, tmp_path, [], {}))
    runner.run_step(report, "integrity", lambda: None)
    assert runner.verdict(report["steps"]) == expected
    assert runner.verdict({}) == "BLOCKED"
