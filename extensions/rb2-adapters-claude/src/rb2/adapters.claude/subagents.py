"""A Claude Agent SDK agent as a ragbits sub-agent (ADR 0244, ADR 0245).

The Claude Agent SDK has no agent object: an agent is the ``ClaudeAgentOptions`` a ``query()`` runs
with, and its output is text unless the options carry an ``output_format`` JSON schema. So a
sub-agent here is a :class:`ClaudeSubagent` — those options plus the Python ``output_type`` the
other SDKs keep on their agent. The driver turns a typed output into the SDK's ``output_format``
and validates the run's ``structured_output`` back into it. A bare ``ClaudeAgentOptions`` is
accepted too: it answers in text, or with its own ``output_format``'s JSON, untyped.

:class:`ClaudeSubagentDriver` is this adapter's ``subagent_driver``: core finds it through the
``claude_agent`` entry point and runs a declared sub-agent with it. The run is the SDK's own
``query()``, translated by the same :class:`ClaudeAguiMapper` that serves a turn. Its model calls
are the ``ResultMessage``'s per-model usage, one ``llm_calls`` row each (``runner._llm_calls``).

:func:`subagent_tool` hands a declared sub-agent to an orchestrating Claude agent as a tool of an
in-process MCP server. A Claude orchestrator served by ``ClaudeAgentAdapter`` takes the sub-agent's
``tool_spec()`` in its ``tools`` instead (ADR 0250).
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import BaseEvent
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, SdkMcpTool, query
from pydantic import TypeAdapter
from rb2.core.subagents import SubagentDeclaration, SubagentOutcome
from rb2.core.tool_declaration import UNSPECIFIED

from .connected_tools import _as_sdk_tool
from .mapper import ClaudeAguiMapper
from .runner import _llm_calls


@dataclass(frozen=True)
class ClaudeSubagent:
    """A Claude agent to declare as a sub-agent: the options its run is made of, and what it answers.

    ``output_type`` is any type Pydantic can give a JSON schema (default ``str``, the run's final
    text). Anything else becomes the run's ``output_format``, and the run's structured output is
    validated into it.

    ``options`` are used as given, with two exceptions: partial messages are always on, so the run
    streams token by token, and unset ``setting_sources`` are empty — like a served Claude agent, a
    sub-agent does not inherit the host machine's Claude settings.
    """

    options: ClaudeAgentOptions = field(default_factory=ClaudeAgentOptions)
    output_type: Any = str


def _as_subagent(agent: Any) -> ClaudeSubagent:
    return agent if isinstance(agent, ClaudeSubagent) else ClaudeSubagent(options=agent)


def _run_options(subagent: ClaudeSubagent) -> ClaudeAgentOptions:
    options = subagent.options
    changes: dict[str, Any] = {"include_partial_messages": True}
    if options.setting_sources is None:
        changes["setting_sources"] = []
    if subagent.output_type is not str:
        schema = TypeAdapter(subagent.output_type).json_schema()
        changes["output_format"] = {"type": "json_schema", "schema": schema}
    return dataclasses.replace(options, **changes)


def _failure(result: ResultMessage) -> str:
    detail = "; ".join(result.errors or []) or result.result or result.subtype
    return f"{result.subtype}: {detail}" if detail != result.subtype else result.subtype


class ClaudeSubagentDriver:
    """Runs a :class:`ClaudeSubagent` (or bare ``ClaudeAgentOptions``) as a sub-agent (ADR 0244)."""

    framework = "claude_agent"

    def accepts(self, agent: Any) -> bool:
        return isinstance(agent, ClaudeSubagent | ClaudeAgentOptions)

    def output_type(self, agent: Any) -> Any:
        subagent = _as_subagent(agent)
        if subagent.output_type is str and subagent.options.output_format is not None:
            return UNSPECIFIED  # the options' own JSON schema; the output is its JSON, untyped
        return subagent.output_type

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        subagent = _as_subagent(agent)
        options = _run_options(subagent)
        mapper = ClaudeAguiMapper()
        result: ResultMessage | None = None
        messages = query(prompt=prompt, options=options)
        try:
            async for message in messages:
                if isinstance(message, ResultMessage):
                    result = message
                for event in mapper.map(message):
                    yield event
        finally:
            # `async for` does not close what it iterates when the body is torn down; closing the
            # SDK's generator is what ends the CLI subprocess behind it.
            await messages.aclose()
        if result is None:
            raise RuntimeError(f"sub-agent {name!r}: the Claude Agent SDK produced no ResultMessage")
        if result.is_error:
            raise RuntimeError(f"sub-agent {name!r}: the Claude run failed ({_failure(result)})")
        if subagent.output_type is not str:
            if result.structured_output is None:
                raise RuntimeError(f"sub-agent {name!r}: the Claude run returned no structured output")
            output: Any = TypeAdapter(subagent.output_type).validate_python(result.structured_output)
        elif options.output_format is not None:
            output = result.structured_output
        else:
            output = result.result or ""
        calls = _llm_calls(result, mapper.last_model or options.model or "")
        for call in calls:
            call["purpose"] = "subagent"
            call["agent_id"] = name
        yield SubagentOutcome(output=output, llm_calls=calls)


subagent_driver = ClaudeSubagentDriver()


def subagent_tool(subagent: SubagentDeclaration) -> SdkMcpTool[Any]:
    """A declared sub-agent as a Claude SDK tool, for an in-process MCP server the orchestrator runs with.

    ``create_sdk_mcp_server("subagents", tools=[subagent_tool(research)])`` in the orchestrator's
    ``mcp_servers``. The model sees the sub-agent's name, description and input schema; calling it
    runs the sub-agent, streams its run, and answers with its structured output as JSON. A sub-run
    that fails is a tool result marked ``is_error``, not a failed turn.

    The sub-run names the call that delegated to it (``parentToolCallId``): the CLI sends that call's
    ``tool_use_id`` with the request, and this package runs the handler under it (``tool_calls``,
    ADR 0253). An orchestrator served by ``ClaudeAgentAdapter`` takes ``subagent.tool_spec()`` in
    the adapter's ``tools`` rather than a server of its own (ADR 0250).
    """
    sdk_tool, _ = _as_sdk_tool(subagent.tool_spec())
    return sdk_tool


__all__ = ["ClaudeSubagent", "ClaudeSubagentDriver", "subagent_driver", "subagent_tool"]
