"""A Pydantic AI ``Agent`` as a ragbits sub-agent (ADR 0244).

:class:`PydanticSubagentDriver` is this adapter's ``subagent_driver``: core finds it through the
``rb2.adapters`` entry point and runs a declared sub-agent with it. The run is the SDK's own
``run_stream_events``, translated to AG-UI by the same ``AGUIEventStream`` that serves a turn, so a
sub-agent's text, reasoning and tool calls look exactly like an agent's. Its structured output is
the run's ``output`` (the agent's ``output_type``), and its model calls are the run's
``ModelResponse``\\ s as ``llm_calls`` rows.

:func:`subagent_tool` hands a declared sub-agent to an orchestrating Pydantic AI agent as a tool.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, get_origin

from ag_ui.core import BaseEvent
from pydantic_ai import Agent, AgentRunResultEvent, Tool
from pydantic_ai.agent import AgentRunResult
from pydantic_ai.messages import ModelResponse
from pydantic_ai.ui import NativeEvent
from pydantic_ai.ui.ag_ui import AGUIEventStream
from rb2.core.subagents import SubagentDeclaration, SubagentOutcome
from rb2.core.tool_declaration import UNSPECIFIED

from .connected_tools import render_tool
from .recording import llm_call_rows


class _SubrunEventStream(AGUIEventStream):
    """An ``AGUIEventStream`` that keeps the run's exception instead of only its ``RUN_ERROR`` text.

    A sub-run that fails must fail its caller — the delegating tool call — with the SDK's own
    exception; the stream would otherwise end in an error event and nothing to raise.
    """

    run_error: Exception | None = None

    async def on_error(self, error: Exception) -> AsyncIterator[BaseEvent]:
        self.run_error = error
        async for event in super().on_error(error):
            yield event


class PydanticSubagentDriver:
    """Runs a Pydantic AI ``Agent`` as a sub-agent (the ``SubagentDriver`` seam, ADR 0244)."""

    framework = "pydantic_ai"

    def accepts(self, agent: Any) -> bool:
        return isinstance(agent, Agent)

    def output_type(self, agent: Any) -> Any:
        # A plain type or a parameterized one (`list[Finding]`) has a schema; a list of output
        # types or an output-mode marker (ToolOutput, NativeOutput, ...) is the SDK's to interpret.
        declared = agent.output_type
        if isinstance(declared, type) or get_origin(declared) is not None:
            return declared
        return UNSPECIFIED

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        result: AgentRunResult[Any] | None = None

        async def native() -> AsyncIterator[NativeEvent]:
            nonlocal result
            # A context manager, so leaving it — run over, failed or torn down — ends the run.
            async with agent.run_stream_events(prompt) as events:
                async for event in events:
                    if isinstance(event, AgentRunResultEvent):
                        result = event.result
                    yield event

        events = _SubrunEventStream()
        async for event in events.transform_stream(native()):
            yield event
        if events.run_error is not None:
            raise events.run_error
        if result is None:
            raise RuntimeError(f"sub-agent {name!r}: the Pydantic AI run ended without a result")
        responses = [message for message in result.new_messages() if isinstance(message, ModelResponse)]
        yield SubagentOutcome(
            output=result.output, llm_calls=llm_call_rows(responses, purpose="subagent", agent_id=name)
        )


subagent_driver = PydanticSubagentDriver()


def subagent_tool(subagent: SubagentDeclaration) -> Tool[Any]:
    """A declared sub-agent as a Pydantic AI ``Tool`` for the agent that delegates to it.

    ``Agent(..., tools=[subagent_tool(research)])``. The model sees the sub-agent's name,
    description and input schema; calling it runs the sub-agent, streams its run under this tool
    call, and answers with its structured output as JSON. A sub-run that fails is a failed tool
    call the model is told about, not a failed turn.
    """
    return render_tool(subagent.tool_spec())


__all__ = ["PydanticSubagentDriver", "subagent_driver", "subagent_tool"]
