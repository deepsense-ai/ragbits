"""Which tool call a v1 tool answers — the id v1 hands its PRE_TOOL step and not the tool (ADR 0253).

v1 runs one tool call in ``Agent._execute_tool``: it awaits
``self.hook_manager.execute_pre_tool(tool_call=..., context=...)`` — the one place the ``ToolCall``
and its id go — and then, in the same task with nothing in between but the hooks' verdict, awaits
the tool's ``on_tool_call`` with the arguments alone. Parallel calls (``parallel_tool_calling``)
each run that pair in a task of their own.

:func:`install` wraps ``HookManager.execute_pre_tool`` so that, once the hooks have let the call
through, it records ``(name, id)`` in a context variable of the running task. A tool this adapter
renders (:func:`rb2.adapters.ragbits.connections.to_tool`) takes that record as its first act —
:func:`take` returns the id when it names this tool, and clears it — and runs its handler inside
:func:`rb2.core.tools.tool_call_scope`. Because both halves run in the call's own task, a
parallel call never sees another's id, and nothing is matched by arguments.

It is a wrapper, not a hook: it does not join, reorder or depend on the agent's hooks, which are
the application's, and it needs nothing registered on an agent the application builds itself.
It changes no ``ToolCall`` and no verdict. Installed process-wide when this package is imported.
If a v1 release moves the step, :func:`install` logs a warning and links nothing — sub-runs go
back to ``parentToolCallId: null`` — and the suite's check of the installed v1 fails.
"""

from __future__ import annotations

import contextvars
import functools
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The call v1 is about to hand a tool, as ``(tool name, call id)``, in the task that will run it.
_pending: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "ragbits_ragbits_pending_tool_call", default=None
)

_INSTALLED = "__ragbits_links_tool_calls__"


def take(tool_name: str) -> str | None:
    """The id of the call v1 is handing ``tool_name`` now, else ``None``; clears it either way."""
    pending = _pending.get()
    if pending is None:
        return None
    _pending.set(None)
    name, call_id = pending
    return call_id if name == tool_name else None


def install() -> bool:
    """Wrap v1's PRE_TOOL step so the tool that follows can name its call. Idempotent."""
    try:
        from ragbits.agents.hooks.manager import HookManager
    except ImportError:  # pragma: no cover - depends on v1's layout
        logger.warning("ragbits has no HookManager; ragbits tool calls will not name their id")
        return False
    original = getattr(HookManager, "execute_pre_tool", None)
    if original is None:  # pragma: no cover - depends on v1's layout
        logger.warning("ragbits HookManager has no execute_pre_tool; ragbits tool calls will not name their id")
        return False
    if getattr(original, _INSTALLED, False):
        return True

    @functools.wraps(original)
    async def execute_pre_tool(self: Any, tool_call: Any, *args: Any, **kwargs: Any) -> Any:
        result = await original(self, tool_call, *args, **kwargs)
        verdict = result[0] if isinstance(result, tuple) and result else None
        name, call_id = getattr(tool_call, "name", None), getattr(tool_call, "id", None)
        runs = getattr(verdict, "decision", "pass") not in ("deny", "ask")
        linkable = runs and isinstance(name, str) and isinstance(call_id, str) and bool(call_id)
        _pending.set((name, call_id) if linkable else None)
        return result

    setattr(execute_pre_tool, _INSTALLED, True)
    setattr(HookManager, "execute_pre_tool", execute_pre_tool)
    return True


def installed() -> bool:
    """Whether the installed v1's PRE_TOOL step is wrapped (the suite pins it against an upgrade)."""
    try:
        from ragbits.agents.hooks.manager import HookManager
    except ImportError:  # pragma: no cover
        return False
    return bool(getattr(getattr(HookManager, "execute_pre_tool", None), _INSTALLED, False))


__all__ = ["install", "installed", "take"]
