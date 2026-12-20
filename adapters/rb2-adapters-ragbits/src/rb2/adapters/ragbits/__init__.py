"""Ragbits v1 adapter for the ragbits AG-UI serving layer — how a v1 app runs on v2.

Installed as its own distribution (``rb2-adapters-ragbits``) so the core serving layer never
imports ragbits v1; ``rb2.core.registration`` resolves this module for ``framework="ragbits"``.

Two levels of compatibility:

- **agent level** — a v1 ``ragbits.agents.Agent`` (its tools, prompts, LLM config, MCP servers) is
  served with ``app.add_agent(factory=build_agent, name="assistant", framework="ragbits")``,
  a custom ``@app.agent`` function or an explicit ``RagbitsAgentAdapter``.
- **application level** — a whole unmodified ``ragbits.chat.interface.ChatInterface`` subclass is
  mounted with :func:`serve_chat_interface`. That path additionally needs ``ragbits-chat``
  installed (the ``chat`` extra); importing it without is a clear ``ImportError``, not a mystery.

**Every export is lazy** (PEP 562). This distribution is a workspace dependency of every ragbits app,
and its ``rb2.extensions`` entry point is loaded at *every* server boot — so an eager
``from .adapter import ...`` here would drag ragbits and LiteLLM into the import graph of servers
that have nothing to do with v1. Nothing loads until something is actually named.
"""

from __future__ import annotations

from typing import Any

AgentHistory = list[dict[str, Any]]

__all__ = [
    "AgentHistory",
    "RagbitsAgentAdapter",
    "RagbitsAguiMapper",
    "RagbitsChatAdapter",
    "RagbitsFunctionAdapter",
    "RagbitsSubagentDriver",
    "agent_runner",
    "build_adapter",
    "build_context",
    "build_ragbits_adapter",
    "build_tools",
    "connected_tools",
    "extension",
    "needs_structured_input",
    "prepare_agent",
    "run_context",
    "serve_chat_interface",
    "stream_run",
    "subagent_driver",
    "subagent_tool",
    "v1_routes",
    "without_instructions",
]

#: export name -> the submodule that defines it.
_EXPORTS = {
    "RagbitsAgentAdapter": "adapter",
    "RagbitsFunctionAdapter": "adapter",
    "agent_runner": "adapter",
    "build_adapter": "adapter",
    "build_ragbits_adapter": "adapter",
    "prepare_agent": "adapter",
    "stream_run": "adapter",
    "needs_structured_input": "adapter",
    "without_instructions": "adapter",
    "build_context": "connections",
    "build_tools": "connections",
    "connected_tools": "connections",
    "RagbitsAguiMapper": "mapper",
    "RagbitsSubagentDriver": "subagents",
    "subagent_driver": "subagents",
    "subagent_tool": "subagents",
    "run_context": "confirmations",
    "RagbitsChatAdapter": "chat_interface",
    "serve_chat_interface": "chat_interface",
    "v1_routes": "routes",
    "extension": "state",
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(f".{module_name}", __name__), name)


def __dir__() -> list[str]:
    return sorted(__all__)
