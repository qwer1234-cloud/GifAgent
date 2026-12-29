"""LangChain task-level tool adapter (optional dependency group ``agent``).

Importing :mod:`app.agent` never imports LangChain; only calling
:func:`app.agent.task_tools.build_task_tools` requires ``langchain-core``
(install with ``uv sync --group agent``).
"""

from app.agent.memory import AgentMemory, PreferenceGrant
from app.agent.tool_context import ToolContext

__all__ = ["AgentMemory", "PreferenceGrant", "ToolContext"]
