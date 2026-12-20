"""Pydantic AI adapter for the ragbits AG-UI serving layer.

Installed as its own distribution (``rb2-adapters-pydantic``) so the core serving layer never
imports the SDK; ``rb2.core.registration`` resolves this module for ``framework="pydantic_ai"``.
"""

from pydantic_ai.messages import ModelMessage

from .adapter import (
    PydanticAgentAdapter,
    PydanticFunctionAdapter,
    agent_runner,
    build_adapter,
    build_input,
    build_pydantic_adapter,
    stream_run,
)
from .connected_tools import RagbitsTools, build_context, build_tools, render_tool
from .declarations import bind_pydantic_tool, declare_pydantic_tool
from .questions import QUESTIONNAIRE_REASON, Question, ask_user_tool, deferred_tool_results
from .recording import RecordingModel, llm_call_rows
from .subagents import PydanticSubagentDriver, subagent_driver, subagent_tool

AgentHistory = list[ModelMessage]

__all__ = [
    "AgentHistory",
    "PydanticAgentAdapter",
    "PydanticFunctionAdapter",
    "PydanticSubagentDriver",
    "QUESTIONNAIRE_REASON",
    "Question",
    "RecordingModel",
    "agent_runner",
    "RagbitsTools",
    "ask_user_tool",
    "bind_pydantic_tool",
    "build_adapter",
    "build_input",
    "build_context",
    "build_tools",
    "declare_pydantic_tool",
    "deferred_tool_results",
    "llm_call_rows",
    "build_pydantic_adapter",
    "render_tool",
    "stream_run",
    "subagent_driver",
    "subagent_tool",
]
