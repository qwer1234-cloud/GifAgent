"""Check UI selection and API imports without starting a Gradio server."""
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gradio as gr
import pytest

from app import ui
from app.ui import api_client, workbench

UI = Path(ui.__file__).parent
LEGACY_ENV = "GIFAGENT_LEGACY_QUEUE_UI"


@pytest.fixture
def launches(monkeypatch):
    calls = []
    monkeypatch.setattr(gr.Blocks, "launch", lambda app, **kwargs: calls.append((app, kwargs)))
    return calls


@pytest.mark.parametrize("value", [None, ""])
def test_default_entry_does_not_import_the_legacy_layout(monkeypatch, launches, value):
    if value is None:
        monkeypatch.delenv(LEGACY_ENV, raising=False)
    else:
        monkeypatch.setenv(LEGACY_ENV, value)
    # The rest of the suite can already have imported the legacy module.
    monkeypatch.delattr(ui, "legacy_candidate_review", raising=False)
    monkeypatch.setitem(sys.modules, "app.ui.legacy_candidate_review", None)
    entry = runpy.run_path(str(UI / "candidate_review.py"), run_name="__main__")
    (app, options), = launches
    assert app is entry["app"] and isinstance(app, gr.Blocks)
    assert options["server_port"] == 7861
    assert entry["launch_kwargs"] is workbench.launch_kwargs


def test_nonempty_switch_uses_the_existing_legacy_app(monkeypatch, launches):
    from app.ui import legacy_candidate_review

    monkeypatch.setenv(LEGACY_ENV, "0")  # Historically any nonempty value selects it.
    monkeypatch.setattr(workbench, "build_workbench", lambda _: pytest.fail("unexpected workbench"))
    entry = runpy.run_path(str(UI / "candidate_review.py"), run_name="__main__")
    (app, options), = launches
    assert app is entry["app"] is legacy_candidate_review.app
    directories = [item for item in app.blocks.values() if getattr(item, "label", "") == "Video Directory"]
    assert len(directories) == 1 and not directories[0].value
    assert options["server_port"] == 7861


def test_media_review_script_runs_with_only_its_sibling_modules(monkeypatch, launches):
    # python app/ui/review.py puts app/ui, not the project root, on sys.path.
    other_paths = [p for p in sys.path if Path(p).resolve() != UI.parents[1]]
    monkeypatch.setattr(sys, "path", [str(UI), *other_paths])
    with patch.dict(sys.modules):
        for name in ("app", "app.ui", "app.ui.api_client", "api_client"):
            sys.modules.pop(name, None)
        entry = runpy.run_path(str(UI / "review.py"), run_name="__main__")
        assert Path(sys.modules["api_client"].__file__) == UI / "api_client.py"
    (app, options), = launches
    assert app is entry["ui"] and options == {"server_name": "127.0.0.1", "server_port": 7860}
    assert entry["API_BASE"] == api_client.API_BASE


def test_review_modules_import_shared_api_default(monkeypatch, launches):
    assert api_client.API_BASE == "http://127.0.0.1:8000"
    monkeypatch.setattr(api_client, "API_BASE", "http://127.0.0.1:18000")
    for name in ("collections", "lab", "profile", "review", "settings", "search"):
        tab = runpy.run_path(str(UI / "tabs" / f"{name}.py"))
        assert tab["API_BASE"] == api_client.API_BASE, name
    assert runpy.run_path(str(UI / "review.py"))["API_BASE"] == api_client.API_BASE
    legacy = runpy.run_path(str(UI / "legacy_candidate_review.py"), run_name="__main__")
    assert legacy["API_BASE"] == api_client.API_BASE
    (app, options), = launches
    assert app is legacy["app"] and options["server_port"] == 7861


def test_layouts_share_display_helpers_but_keep_their_module_names():
    from app.ui import legacy_candidate_review as legacy
    from app.ui.tabs import control, profile, review

    assert review._folder_label is legacy._folder_label
    assert review._safe_float is legacy._safe_float
    assert review._format_api_error is legacy._format_api_error
    assert review.next_reviewable_folder is legacy.next_reviewable_folder
    assert profile.profile_publish_choices is legacy.profile_publish_choices
    assert control.is_batch_command_line is legacy.is_batch_command_line

    row = dict(relative_folder="A/B", count=5, missing_count=1, unmaterialized_count=2)
    assert legacy._folder_label(row) == "  A/B (5, 2 new, 1 missing)"
    assert legacy._folder_label({}) == ". (0)"
    folders = [{"folder": name} for name in "ABCD"]
    assert legacy.next_reviewable_folder(folders[:3], folders[1:][::-1], "B") == "C"
    assert legacy.next_reviewable_folder(folders[:3], folders[3:], "A") == "D"
    assert legacy.next_reviewable_folder(folders, folders[:1], "A") is None
    assert legacy.profile_publish_choices({"profiles": None}) == ([], None)


@pytest.mark.parametrize("module_name", ["app.ui.tabs.control", "app.ui.legacy_candidate_review"])
@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_process_lookup_keeps_local_dependency_hooks(monkeypatch, module_name, platform):
    from importlib import import_module

    module = import_module(module_name)
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return SimpleNamespace(stdout=" scripts/test_video_batch.py  ", returncode=0)

    monkeypatch.setattr(module, "os", SimpleNamespace(name=platform))
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=run, CREATE_NO_WINDOW=123))
    assert module.get_process_command_line("invalid") is None
    assert module.is_batch_process(42)
    (command, options), = calls
    assert options["timeout"] == 3
    if platform == "nt":
        assert command[0] == "powershell" and "ProcessId = 42" in command[-1]
        assert options["creationflags"] == 123
    else:
        assert command == ["ps", "-p", "42", "-o", "args="]
        assert "creationflags" not in options
    monkeypatch.setattr(module, "get_process_command_line", lambda _: "another-program")
    assert not module.is_batch_process(42)
