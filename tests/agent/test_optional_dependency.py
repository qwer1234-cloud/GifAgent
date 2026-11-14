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
    """An isolated subprocess with langchain blocked gets the hint.

    Runs out-of-process because a previous in-process tool test caches
    ``langchain_core.tools`` in ``sys.modules``, so blocking only the
    top-level module cannot simulate a missing dependency there.
    """
    code = (
        _BLOCKER_PREFIX
        + "import app.agent.task_tools as tt\n"
        "try:\n"
        "    tt.build_task_tools(lambda: None, lambda i: None)\n"
        "except RuntimeError as exc:\n"
        "    assert 'uv sync --group agent' in str(exc), str(exc)\n"
        "    print('hint-ok')\n"
        "else:\n"
        "    raise AssertionError('expected RuntimeError')\n"
    )
    result = _run_python(code)
    assert result.returncode == 0, result.stderr
    assert "hint-ok" in result.stdout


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
