"""An OpenAI Agents SDK ``Agent`` as a ragbits sub-agent (ADR 0244).

:class:`OpenAISubagentDriver` is this adapter's ``subagent_driver``: core finds it through the
``rb2.adapters`` entry point and runs a declared sub-agent with it. The run is the SDK's own
``Runner.run_streamed``, translated by the same :class:`OpenAIAguiMapper` that serves a turn. Its
structured output is the run's ``final_output`` (the agent's ``output_type``), and its model calls
are the run's raw responses, each billed to the model that served it.

:func:`subagent_tool` hands a declared sub-agent to an orchestrating OpenAI agent as a tool.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import BaseEvent
from agents import Agent, FunctionTool, Runner
from agents.agent_output import AgentOutputSchemaBase
from agents.tool_context import ToolContext
from rb2.core.subagents import SubagentDeclaration, SubagentOutcome
from rb2.core.tool_declaration import UNSPECIFIED
from rb2.core.tools import tool_call_scope

from .mapper import OpenAIAguiMapper
from .runner import _llm_calls


class OpenAISubagentDriver:
    """Runs an OpenAI Agents ``Agent`` as a sub-agent (the ``SubagentDriver`` seam, ADR 0244)."""

    framework = "openai_agents"

    def accepts(self, agent: Any) -> bool:
        return isinstance(agent, Agent)

    def output_type(self, agent: Any) -> Any:
        declared = agent.output_type
        if declared is None:
            return str  # the SDK's default: the final message's text
        if isinstance(declared, AgentOutputSchemaBase):
            return UNSPECIFIED  # a hand-written output schema is the SDK's to interpret
        return declared

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        mapper = OpenAIAguiMapper()
        result = Runner.run_streamed(agent, prompt)
        try:
            async for event in result.stream_events():
                for agui_event in mapper.map(event):
                    yield agui_event
        finally:
            # A torn-down caller must not leave the SDK's background run going.
            if not result.is_complete:
                result.cancel()
        calls = _llm_calls(result, mapper.last_model or str(agent.model or ""))
        for call in calls:
            call["model"] = mapper.models_by_response.get(call.get("provider_response_id")) or call["model"]
            call["purpose"] = "subagent"
            call["agent_id"] = name
        yield SubagentOutcome(output=result.final_output, llm_calls=calls)


subagent_driver = OpenAISubagentDriver()


def subagent_tool(subagent: SubagentDeclaration) -> FunctionTool:
    """A declared sub-agent as an OpenAI Agents ``FunctionTool`` for the agent that delegates to it.

    ``Agent(..., tools=[subagent_tool(research)])``. Built on the declared schema rather than one
    the SDK infers, and handed the SDK's tool call id, so the sub-run streams under the call that
    delegated to it. It answers with the structured output as JSON text; a sub-run that fails is a
    failed tool call the model is told about.
    """
    spec = subagent.tool_spec()

    async def invoke(ctx: ToolContext[Any], arguments: str) -> str:
        with tool_call_scope(getattr(ctx, "tool_call_id", None)):
            result = await spec.handler(**json.loads(arguments or "{}"))
        return result if isinstance(result, str) else json.dumps(result)

    return FunctionTool(
        name=spec.name,
        description=spec.description,
        params_json_schema=spec.parameters,
        on_invoke_tool=invoke,
        # The declaration's schema passed the cross-adapter gate (ADR 0242) but may keep defaults,
        # which strict mode refuses; the bound handler validates the arguments itself.
        strict_json_schema=False,
    )


__all__ = ["OpenAISubagentDriver", "subagent_driver", "subagent_tool"]
