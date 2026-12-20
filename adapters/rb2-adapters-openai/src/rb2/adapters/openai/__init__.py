"""OpenAI Agents SDK adapter for the ragbits AG-UI serving layer.

Installed as its own distribution (``rb2-adapters-openai``) so the core serving layer never
imports the SDK; ``rb2.core.registration`` resolves this module for ``framework="openai_agents"``.

Two serving shapes (mirroring the Pydantic adapter): ``OpenAIAgentAdapter`` for a bring-your-own
``agents.Agent`` served via ``app.add_adapter(adapter)``, and ``OpenAIFunctionAdapter`` for a
function registered with ``app.agent`` — the latter is what ``build_adapter`` builds.
"""

from __future__ import annotations

from agents import TResponseInputItem

from .adapter import (
    OpenAIAgentAdapter,
    OpenAIFunctionAdapter,
    build_adapter,
    build_input,
    build_openai_adapter,
)
from .connected_tools import build_context, build_tools
from .mapper import OpenAIAguiMapper
from .subagents import OpenAISubagentDriver, subagent_driver, subagent_tool

AgentHistory = list[TResponseInputItem]

__all__ = [
    "AgentHistory",
    "OpenAIAgentAdapter",
    "OpenAIAguiMapper",
    "OpenAIFunctionAdapter",
    "OpenAISubagentDriver",
    "build_adapter",
    "build_input",
    "build_context",
    "build_tools",
    "build_openai_adapter",
    "subagent_driver",
    "subagent_tool",
]
