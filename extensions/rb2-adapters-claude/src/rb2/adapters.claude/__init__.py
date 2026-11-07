"""Claude Agent SDK adapter for the ragbits AG-UI serving layer.

Installed as its own distribution (``rb2-adapters-claude``) so the core serving layer never
imports the SDK; ``rb2.core.registration`` resolves this module for ``framework="claude_agent"``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .adapter import ClaudeAgentAdapter
from .connected_tools import build_context, build_tools
from .mapper import ClaudeAguiMapper
from .subagents import ClaudeSubagent, ClaudeSubagentDriver, subagent_driver, subagent_tool
from .tool_calls import install as _link_tool_calls

if TYPE_CHECKING:
    from rb2.core.registration import AgentRegistration

# An in-process MCP tool handler runs under the id of the tool call it answers (ADR 0253), so a
# sub-agent it starts names the call that delegated to it.
_link_tool_calls()


def build_adapter(registration: AgentRegistration):
    """``init_agent``-style function registration is not implemented for this SDK yet.

    The Claude Agent SDK's orchestration (session resume, the database session store) lives inside
    the adapter, not the agent function — serve ``ClaudeAgentAdapter`` directly via
    ``create_app(adapters=...)`` instead.
    """
    raise NotImplementedError(
        f"agent {registration.name!r}: framework='claude_agent' does not support init_agent yet; "
        "use ClaudeAgentAdapter with create_app(adapters=...)"
    )


__all__ = [
    "ClaudeAgentAdapter",
    "ClaudeAguiMapper",
    "ClaudeSubagent",
    "ClaudeSubagentDriver",
    "build_adapter",
    "build_context",
    "build_tools",
    "subagent_driver",
    "subagent_tool",
]
