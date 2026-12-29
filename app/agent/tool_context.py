"""Trusted per-call tool context provider.

The context is supplied by the trusted host, never derived from model
arguments: the model cannot write itself into the authorization set.  A
host embeds this module in a runtime where per-call context comes from a
RunnableConfig captured via ``contextvars`` or a per-call closure — the
mapping rules live in the host example (``scripts/demo_task_tools.py``).
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Mapping

from app.task_engine.execution_models import (
    AccessContext,
    SubmissionContext,
)

# Hosts that dispatch tool calls inside a request scope can publish the
# current ToolContext here (e.g. from a RunnableConfig); the default
# provider consults it before falling back.
_CURRENT_TOOL_CONTEXT: ContextVar[ToolContext | None] = ContextVar(
    "gifagent_current_tool_context", default=None
)


@dataclass(frozen=True)
class ToolContext:
    """Per-call trusted context for the task and memory tools."""

    access: AccessContext
    submission: SubmissionContext | None


def set_current_tool_context(context: ToolContext | None) -> Token[ToolContext | None]:
    """Publish the context for the current call scope (host-side hook)."""
    token = _CURRENT_TOOL_CONTEXT.set(context)
    return token


def reset_current_tool_context(token: Token[ToolContext | None]) -> None:
    _CURRENT_TOOL_CONTEXT.reset(token)


def build_context_provider(
    context: ToolContext | None = None,
) -> Any:
    """Return a provider callable used by ``build_task_tools``.

    The returned provider receives the tool input mapping and resolves
    the trusted context in order:
      1. a context published for the current call scope (contextvars —
         how a host bridges a RunnableConfig into the tool call), then
      2. the fixed context captured when the provider was created.
    Model arguments are never consulted for authorization.
    """

    def _provider(tool_input: Mapping[str, Any]) -> ToolContext:
        current = _CURRENT_TOOL_CONTEXT.get()
        if current is not None:
            return current
        if context is not None:
            return context
        raise MissingToolContextError(
            "no trusted tool context available for this call"
        )

    return _provider


class MissingToolContextError(Exception):
    """Raised when no trusted context exists for a tool call."""
