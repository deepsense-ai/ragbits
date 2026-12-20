"""LangGraph's native streams, memory and tools at the ragbits adapter seam."""

from typing import TypedDict

from langchain_core.messages import BaseMessage

from .adapter import LangGraphFunctionAdapter, agent_runner, build_adapter
from .tools import build_context, build_tools, render_tool


class AgentHistory(TypedDict):
    """Minimum graph state. Extend with the graph’s other JSON-serializable fields."""

    messages: list[BaseMessage]


__all__ = [
    "AgentHistory",
    "LangGraphFunctionAdapter",
    "agent_runner",
    "build_adapter",
    "build_context",
    "build_tools",
    "render_tool",
]
