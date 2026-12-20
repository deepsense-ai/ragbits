"""A ragbits v1 ``Agent`` as a ragbits sub-agent.

:class:`RagbitsSubagentDriver` is this adapter's ``subagent_driver``: core finds it through the
``ragbits`` entry point and runs a declared sub-agent with it. The run is v1's own
``Agent.run_streaming``, translated by the same :class:`RagbitsAguiMapper` that serves a turn, so a
sub-agent's text, reasoning and tool calls look exactly like an agent's.

**Its output is the agent's prompt's.** A v1 agent's typed output is its ``Prompt`` class's
``output_type`` (``Prompt[QuestionInput, Findings]``); a ``str`` prompt answers in text. A streamed
run only accumulates the text, so a typed answer is parsed with that prompt's own
``parse_response`` — the parser v1's non-streaming ``run`` uses. Its model calls are the run's
``Usage.requests``, one ``llm_calls`` row each (``usage.llm_calls``).

**Its input is the prompt's.** A ``str``-prompt agent runs on the rendered prompt as its message. A
``Prompt``-class agent takes a Pydantic model. Declare the sub-agent with
``input_type=`` set to that model and the driver receives the validated instance directly.

**One declared agent, many runs.** A v1 ``Agent`` is not run-safe (see ``adapter.py``): it may write
its history back and mutate a prompt instance. A sub-agent is one object every turn and every
concurrent call shares, so each run is a shallow copy that keeps no history.

:func:`subagent_tool` hands a declared sub-agent to an orchestrating v1 agent as a tool.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import json
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import BaseEvent
from pydantic import BaseModel, TypeAdapter, ValidationError
from rb2.adapter import SubagentDeclaration, SubagentOutcome

from ragbits.agents import Agent
from ragbits.agents.tool import Tool
from ragbits.core.prompt import Prompt
from ragbits.core.prompt.base import BasePrompt

from .connections import to_tool
from .mapper import RagbitsAguiMapper
from .usage import llm_calls


def _prompt_class(agent: Agent[Any, Any, Any]) -> type[Prompt[Any, Any]] | None:
    """The ``Prompt`` class v1 builds this agent's prompt from, in v1's own order of precedence."""
    for candidate in (getattr(agent, "prompt_cls", None), agent.prompt):
        if isinstance(candidate, type) and issubclass(candidate, Prompt):
            return candidate
    if isinstance(agent.prompt, Prompt):
        return type(agent.prompt)
    return None


def _run_copy(agent: Agent[Any, Any, Any]) -> Agent[Any, Any, Any]:
    """A per-run copy of the declared agent that writes nothing back to it."""
    run = copy.copy(agent)
    run.keep_history = False
    run.history = list(agent.history)
    if isinstance(agent.prompt, Prompt):
        # v1 appends the run's message to a prompt *instance* in place.
        run.prompt = copy.deepcopy(agent.prompt)
    return run


def _run_input(agent: Agent[Any, Any, Any], prompt: str, name: str) -> Any:
    """The rendered prompt in the shape the agent's prompt takes: the text, or its input model."""
    prompt_cls = _prompt_class(agent)
    if prompt_cls is None or isinstance(agent.prompt, Prompt):
        return prompt
    input_type = prompt_cls.input_type
    if not (isinstance(input_type, type) and issubclass(input_type, BaseModel)):
        raise TypeError(f"sub-agent {name!r}: its prompt {prompt_cls.__name__} takes no input to run it on")
    try:
        return input_type.model_validate_json(prompt)
    except ValidationError as exc:
        raise TypeError(
            f"sub-agent {name!r}: its prompt {prompt_cls.__name__} takes a {input_type.__name__}, not text; "
            f"declare it with input_type={input_type.__name__}"
        ) from exc


class RagbitsSubagentDriver:
    """Runs a ragbits v1 ``Agent`` as a sub-agent (the ``SubagentDriver`` seam)."""

    framework = "ragbits"

    def accepts(self, agent: Any) -> bool:
        return isinstance(agent, Agent)

    def output_type(self, agent: Any) -> Any:
        prompt_cls = _prompt_class(agent)
        return prompt_cls.output_type if prompt_cls is not None else str

    def stream_input(
        self, agent: Any, value: BaseModel, *, name: str
    ) -> AsyncIterator[BaseEvent | SubagentOutcome] | None:
        prompt_cls = _prompt_class(agent)
        if prompt_cls is None or isinstance(agent.prompt, Prompt):
            return None
        expected = prompt_cls.input_type
        if not (isinstance(expected, type) and issubclass(expected, BaseModel) and isinstance(value, expected)):
            return None
        return self.stream(agent, value, name=name)

    async def stream(
        self, agent: Any, prompt: str | BaseModel, *, name: str
    ) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        run = _run_copy(agent)
        mapper = RagbitsAguiMapper()
        handle = run.run_streaming(_run_input(agent, prompt, name) if isinstance(prompt, str) else prompt)
        final_prompt: BasePrompt | None = None
        try:
            async for item in handle:
                if isinstance(item, BasePrompt):
                    final_prompt = item
                for event in mapper.map(item):
                    yield event
            for event in mapper.finish():
                yield event
        finally:
            # `async for` does not close what it iterates when the body is torn down, and the
            # handle has no close of its own: close v1's generator so its tools and MCP calls stop.
            generator = getattr(handle, "_generator", None)
            if generator is not None:
                await generator.aclose()
        if mapper.confirmations:
            raise RuntimeError(
                f"sub-agent {name!r} asked to confirm a tool call ({mapper.confirmations[0].tool_name}); "
                "a sub-run cannot be resumed with an answer"
            )
        output_type = self.output_type(agent)
        if output_type is str:
            output: Any = handle.content
        elif final_prompt is not None and hasattr(final_prompt, "parse_response"):
            output = await final_prompt.parse_response(handle.content)
        else:
            output = TypeAdapter(output_type).validate_json(handle.content)
        rows = llm_calls(handle.usage)
        for row in rows:
            row["purpose"] = "subagent"
            row["agent_id"] = name
        yield SubagentOutcome(output=output, llm_calls=rows)


subagent_driver = RagbitsSubagentDriver()


def subagent_tool(subagent: SubagentDeclaration) -> Tool:
    """A declared sub-agent as a v1 ``Tool`` for the agent that delegates to it.

    ``Agent(..., tools=[subagent_tool(research)])``. The model sees the sub-agent's name,
    description and input schema; calling it runs the sub-agent, streams its run, and answers with
    its structured output as JSON. A sub-run that fails is a failed tool call the model is told
    about, not a failed turn.

    The sub-run names the call that delegated to it (``parentToolCallId``): v1 hands that call's id
    only to its PRE_TOOL step, and ``to_tool`` picks it up from there (``tool_calls``).
    """
    spec = subagent.tool_spec()
    handler = spec.handler

    @functools.wraps(handler)
    async def answer(**arguments: Any) -> Any:
        # v1 puts `str(result)` in the model's tool message: a dict would reach it as a Python repr.
        result = await handler(**arguments)
        return result if isinstance(result, str) else json.dumps(result)

    return to_tool(dataclasses.replace(spec, handler=answer))


__all__ = ["RagbitsSubagentDriver", "subagent_driver", "subagent_tool"]
