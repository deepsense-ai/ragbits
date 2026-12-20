"""OpenAI Agents SDK adapter for the ragbits AG-UI serving layer.

Installed as its own distribution (``rb2-adapters-openai``) so the core serving layer never
imports the SDK; ``rb2.core.registration`` resolves this module for ``framework="openai_agents"``.

``app.add_agent`` and ``@app.agent`` both use ``OpenAIFunctionAdapter``. To configure
``OpenAIAgentAdapter`` directly, use ``app.add_adapter(adapter)``.
"""

from __future__ import annotations

from agents import TResponseInputItem

from .adapter import (
    OpenAIAgentAdapter,
    OpenAIFunctionAdapter,
    agent_runner,
    build_adapter,
    build_input,
    build_openai_adapter,
)
from .connected_tools import build_context, build_tools
from .mapper import OpenAIAguiMapper
from .streaming import stream_run
from .subagents import OpenAISubagentDriver, subagent_driver, subagent_tool

AgentHistory = list[TResponseInputItem]

__all__ = [
    "AgentHistory",
    "OpenAIAgentAdapter",
    "OpenAIAguiMapper",
    "OpenAIFunctionAdapter",
    "OpenAISubagentDriver",
    "agent_runner",
    "build_adapter",
    "build_input",
    "build_context",
    "build_tools",
    "build_openai_adapter",
    "stream_run",
    "subagent_driver",
    "subagent_tool",
]
