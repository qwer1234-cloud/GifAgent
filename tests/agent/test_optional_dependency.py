"""Optional-dependency behavior for the LangChain adapter.

Verifies that ``app.agent`` imports without LangChain, that building
tools without ``langchain-core`` produces the documented install hint,
and that blocking LangChain imports does not break the API/Worker
entry-point imports.  All subprocess payloads are static program text
owned by this test file.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_BLOCKER_PREFIX = (
    "import sys\n"
    "class _Blocker:\n"
    "    def find_spec(self, name, path=None, target=None):\n"
    "        if name.startswith('langchain'):\n"
    "            raise ImportError(f'{name} blocked for test')\n"
    "        return None\n"
    "sys.meta_path.insert(0, _Blocker())\n"
)


def _run_python(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_import_app_agent_without_langchain() -> None:
    """A fresh interpreter imports app.agent without any langchain module."""
    code = (
        "import sys; import app.agent, app.agent.task_tools, "
        "app.agent.tool_context, app.agent.tool_models; "
        "assert 'langchain_core' not in sys.modules, 'langchain leaked'; "
        "print('agent-import-ok')"
    )
    result = _run_python(code)
    assert result.returncode == 0, result.stderr
    assert "agent-import-ok" in result.stdout


def test_build_task_tools_requires_langchain_with_install_hint() -> None:
    """Blocking langchain_core yields the documented install hint."""
    import sys as _sys

    from app.agent.task_tools import INSTALL_HINT, build_task_tools

    def _factory():
        raise AssertionError("connection factory must not be called")

    saved = _sys.modules.pop("langchain_core", None)
    _sys.modules["langchain_core"] = None  # import raises ImportError
    try:
        with pytest.raises(RuntimeError) as exc:
            build_task_tools(_factory, lambda tool_input: None)
        assert INSTALL_HINT in str(exc.value)
    finally:
        if saved is not None:
            _sys.modules["langchain_core"] = saved
        else:
            _sys.modules.pop("langchain_core", None)


def test_blocked_langchain_import_does_not_break_entries() -> None:
    """A subprocess without langchain-core still imports API and Worker."""
    code = (
        _BLOCKER_PREFIX
        + "import app.task_engine.worker, app.routers.tasks, "
        "app.task_engine.orchestrator, app.task_engine.execution_service; "
        "print('entries-ok')"
    )
    result = _run_python(code)
    assert result.returncode == 0, result.stderr
    assert "entries-ok" in result.stdout
