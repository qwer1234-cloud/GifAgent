import json
import os
import sqlite3
from pathlib import Path

import pytest

from app.packaging_safety import (
    SafetyError, ProgramSwap, backup_gifs, sha256, verify_backup,
)
from app.runtime_lock import RuntimeLock


def put(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_backup_only_copies_exported_gifs_once(tmp_path):
    exports = tmp_path / "data/exports"
    put(exports / "sub/a.GIF", "first")
    put(exports / "other/a.gif", "second")
    put(exports / "unrelated.db", "private")
    put(exports / "sub/meta.json", "meta")
    put(tmp_path / "data/task_work/gif_clip/temp.gif", "temp")
    dest = tmp_path / "backup"
    backup_gifs([exports, exports / "sub", tmp_path / "absent"], dest)
    entries = verify_backup(dest)["files"]
    assert {Path(e["source"]).relative_to(exports).as_posix() for e in entries} == {"sub/a.GIF", "other/a.gif"}
    assert {(dest / e["copy"]).read_text() for e in entries} == {"first", "second"}
    assert len(entries) == 2
    (dest / entries[0]["copy"]).write_text("corrupt")
    with pytest.raises(SafetyError, match="backup"):
        verify_backup(dest)


def test_verify_legacy_full_backup(tmp_path):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.execute("create table ratings(score integer)")
    entry = {"source": "original.db", "copy": db.name, "sha256": sha256(db)}
    put(tmp_path / "backup.json", json.dumps({"files": [entry], "databases": [entry]}))
    verify_backup(tmp_path)


def test_refuse_backup_inside_source(tmp_path):
    put(tmp_path / "exports/x.gif", "x")
    with pytest.raises(SafetyError):
        backup_gifs([tmp_path / "exports"], tmp_path / "exports/backup")


def test_backup_space_failure_preserves_data(tmp_path, monkeypatch):
    import app.packaging_safety as safety
    put(tmp_path / "exports/x.gif", "x")
    monkeypatch.setattr(safety.shutil, "disk_usage", lambda p: type("Usage", (), {"free": 0})())
    with pytest.raises(SafetyError, match="space"):
        backup_gifs([tmp_path / "exports"], tmp_path / "backup")
    assert (tmp_path / "exports/x.gif").read_text() == "x"
    assert not (tmp_path / "backup/backup.json").exists()


def test_runtime_lock_excludes_maintenance(tmp_path):
    with RuntimeLock(tmp_path, exclusive=False):
        with RuntimeLock(tmp_path, exclusive=False):
            with pytest.raises(RuntimeError, match="maintenance|running"):
                with RuntimeLock(tmp_path, exclusive=True):
                    pass
    with RuntimeLock(tmp_path, exclusive=True):
        with pytest.raises(RuntimeError, match="maintenance|running"):
            with RuntimeLock(tmp_path, exclusive=False):
                pass


def setup_swap(tmp_path):
    installed, staged, release = (tmp_path / x for x in ("installed", "staged", "release"))
    for base, text in ((installed, "old"), (staged, "new")):
        put(base / "GifAgentUI.exe", text)
        put(base / "_internal/module", text)
        put(base / "version_manifest.json", text)
    put(installed / "data/ratings", "precious")
    return installed, staged, release


def test_swap_and_rollback_leave_user_state(tmp_path):
    installed, staged, release = setup_swap(tmp_path)
    swap = ProgramSwap(installed, staged, release)
    swap.install()
    assert (installed / "GifAgentUI.exe").read_text() == "new"
    swap.rollback()
    assert (installed / "GifAgentUI.exe").read_text() == "old"
    assert (installed / "data/ratings").read_text() == "precious"


def test_crash_after_move_recovers_using_journal(tmp_path, monkeypatch):
    installed, staged, release = setup_swap(tmp_path)
    real = os.replace
    calls = 0
    def crash(src, dst):
        nonlocal calls
        result = real(src, dst)
        if Path(src).name == "_internal":
            calls += 1
            if calls == 1:
                raise KeyboardInterrupt("simulated power loss")
        return result
    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        ProgramSwap(installed, staged, release).install()
    monkeypatch.setattr(os, "replace", real)
    ProgramSwap(installed, staged, release).rollback()
    assert (installed / "GifAgentUI.exe").read_text() == "old"
    assert (installed / "_internal/module").read_text() == "old"
    assert (installed / "data/ratings").read_text() == "precious"


def test_rollback_refuses_unknown_program(tmp_path):
    installed, staged, release = setup_swap(tmp_path)
    swap = ProgramSwap(installed, staged, release)
    swap.install()
    put(installed / "GifAgentUI.exe", "other release")
    with pytest.raises(SafetyError, match="changed|unknown"):
        swap.rollback()
    assert (installed / "GifAgentUI.exe").read_text() == "other release"


def test_database_connection_obeys_maintenance(tmp_path):
    from app.runtime_lock import connect_database
    with RuntimeLock(tmp_path, exclusive=True):
        with pytest.raises(RuntimeError):
            connect_database(tmp_path / "test.db")
    conn = connect_database(tmp_path / "test.db")
    with pytest.raises(RuntimeError):
        with RuntimeLock(tmp_path, exclusive=True):
            pass
    conn.close()
    with RuntimeLock(tmp_path, exclusive=True):
        pass


def test_cli_discovers_final_gif_roots_and_database_locks(tmp_path, monkeypatch):
    for key in ("GIFAGENT_CONFIG", "GIFAGENT_TASK_DB", "GIFAGENT_LIBRARY_DB",
                "GIFAGENT_ADAPTIVE_SOURCE_ROOT", "GIFAGENT_FAVORITE_GIF_DEST", "GIFAGENT_PBF_DEST"):
        monkeypatch.delenv(key, raising=False)
    from scripts.package_exe import discover
    put(tmp_path / "configs/models.yaml", "paths:\n  exports_dir: ../external/gifs\n"
        "database:\n  path: ../external/library.db\nmedia:\n  source_dir: ../videos\n")
    put(tmp_path / "dist/GifAgentUI/configs/models.yaml", "export_base_dir: custom/exports")
    result = discover(tmp_path)
    assert set(result["gif_roots"]) == set(map(str, [
        tmp_path / "data/exports", tmp_path / "dist/GifAgentUI/data/exports",
        (tmp_path / "../external/gifs").resolve(), tmp_path / "dist/GifAgentUI/custom/exports",
        Path.home() / "Desktop/entertainment/favorite_gifs",
    ]))
    assert str((tmp_path / "../external/library.db").resolve()) in result["database_paths"]


def test_cli_isolation_uses_no_real_model_config(tmp_path, monkeypatch):
    from scripts.package_exe import isolated_environment
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_pass")
    cfg, env = isolated_environment(tmp_path)
    assert "PYTEST_ADDOPTS" not in env
    import yaml
    settings = yaml.safe_load(cfg.read_text())
    assert settings["database"]["path"] == str(tmp_path / "data/library.db")
    assert settings["video_paths"] == []
    assert env["GIFAGENT_SCRIPT_RUNTIME"] == str(tmp_path)


def test_explicit_reload_keeps_isolated_config_unless_a_path_is_supplied(tmp_path, monkeypatch):
    from app import config
    from scripts.package_exe import isolated_environment

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_config", {})
    path, _ = isolated_environment(tmp_path / "sandbox")
    put(tmp_path / "configs/models.yaml", "origin: repo")
    monkeypatch.setenv("GIFAGENT_CONFIG", str(path))
    assert config.load_config()["video_paths"] == []
    assert config.load_config("configs/models.yaml") == {"origin": "repo"}
    monkeypatch.delenv("GIFAGENT_CONFIG")
    assert config.load_config() == {"origin": "repo"}


def test_junction_target_is_backed_up(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction")
    import subprocess
    put(tmp_path / "target/asset.gif", "asset")
    (tmp_path / "data").mkdir()
    # Native PowerShell literal parameters, no shell filesystem mutation chain.
    env = dict(os.environ, PACKAGING_TEST_LINK=str(tmp_path / "data/exports"), PACKAGING_TEST_TARGET=str(tmp_path / "target"))
    result = subprocess.run(["powershell", "-NoProfile", "-Command",
        'New-Item -ItemType Junction -Path $env:PACKAGING_TEST_LINK -Target $env:PACKAGING_TEST_TARGET | Out-Null'],
        env=env, capture_output=True)
    assert result.returncode == 0, result.stderr
    backup = backup_gifs([tmp_path / "data/exports", tmp_path / "target"], tmp_path / "backup")
    assert [e["source"] for e in backup["files"]] == [str(tmp_path / "target/asset.gif")]


def test_corrupt_gif_copy_stops_backup_before_manifest(tmp_path, monkeypatch):
    import app.packaging_safety as safety
    put(tmp_path / "exports/a.gif", "original")
    monkeypatch.setattr(safety, "sha256", lambda path: "wrong digest")
    with pytest.raises(SafetyError, match="verification failed"):
        backup_gifs([tmp_path / "exports"], tmp_path / "backup")
    assert not (tmp_path / "backup/backup.json").exists()


def test_windows_guard_blocks_launch_and_allows_rename(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows image launch exclusion")
    import shutil
    import subprocess
    from app.packaging_safety import exclude_executable_launch, sha256
    exe = tmp_path / "cmd.exe"
    shutil.copy2(Path(os.environ["SystemRoot"]) / "System32/cmd.exe", exe)
    with exclude_executable_launch(exe, sha256(exe)):
        with pytest.raises(OSError):
            subprocess.run([str(exe), "/c", "exit", "0"], check=True)
        os.replace(exe, tmp_path / "old.exe")
    assert (tmp_path / "old.exe").is_file()


@pytest.mark.parametrize("crash_move", range(1, 7))
def test_all_install_move_crash_boundaries(tmp_path, monkeypatch, crash_move):
    installed, staged, release = setup_swap(tmp_path)
    original = os.replace
    count = 0
    def crash(src, dst):
        nonlocal count
        original(src, dst)
        if Path(src).name in ProgramSwap.names:
            count += 1
            if count == crash_move:
                raise KeyboardInterrupt()
    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        ProgramSwap(installed, staged, release).install()
    monkeypatch.setattr(os, "replace", original)
    ProgramSwap(installed, staged, release).rollback()
    assert (installed / "GifAgentUI.exe").read_text() == "old"
    assert (installed / "_internal/module").read_text() == "old"


@pytest.mark.parametrize("classname,name,code", [
    ("tests.safety", "data_loss", 1),
    ("tests.test_active_review_api.TestProfilePreview", "test_preview_does_not_publish", 1),
    ("tests.token_sprint.test_snapshot_fts_rebuild.TestRebuildContract",
     "test_rebuild_without_clear_skips_when_state_complete", 0),
])
def test_junit_rejects_failures_including_old_exceptions(tmp_path, classname, name, code):
    from scripts.package_exe import check_tests
    report = tmp_path / "tests.xml"
    put(report, f'<testsuites><testsuite><testcase classname="{classname}" name="{name}"><failure/></testcase></testsuite></testsuites>')
    with pytest.raises(SafetyError, match="Test gate"):
        check_tests(code, report)


def test_test_gate_does_not_accept_an_all_skipped_suite(tmp_path):
    from scripts.package_exe import check_tests

    report = tmp_path / "tests.xml"
    put(report, "<testsuite><testcase><skipped/></testcase></testsuite>")
    with pytest.raises(SafetyError, match="all cases were skipped"):
        check_tests(0, report)
    put(report, "<testsuite><testcase/><testcase><skipped/></testcase></testsuite>")
    assert check_tests(0, report) == {"cases": 2, "skipped": 1, "known_failures": []}


def test_no_skip_backup_option():
    from scripts.package_exe import main
    with pytest.raises(SystemExit) as exc:
        main(["--no-backup"])
    assert exc.value.code == 2


def test_isolated_launcher_does_not_initialize_installed_data(tmp_path, monkeypatch):
    from scripts.package_exe import isolated_environment
    from app.ui import launcher
    import runpy
    import sys
    _, env = isolated_environment(tmp_path / "smoke")
    for key, value in env.items():
        if key.startswith(("GIFAGENT_", "RELEASE_")):
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["GifAgentUI.exe", "--run-script", "dummy.py"])
    monkeypatch.setattr(launcher, "_setup_runtime_files", lambda _: pytest.fail("Touched installed data"))
    monkeypatch.setattr(runpy, "run_path", lambda *a, **kw: None)
    monkeypatch.chdir(tmp_path)
    assert launcher._run_script_mode()
    assert Path.cwd() == tmp_path / "smoke"
