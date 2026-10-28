"""Pydantic AI *function* adapter tests — the multi-run turn accounting from ADR 0008.

A function may fan out and yield an ``AgentRunResultEvent`` per sub-run before streaming a final
run. The adapter must accumulate usage/llm_calls across every run and take memory from the last.
Uses TestModel — real AG-UI event stream, no network, no DB.
"""

from __future__ import annotations

import json

from ag_ui.core import EventType, RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.models.test import TestModel
from rb2.adapters.pydantic import PydanticFunctionAdapter
from rb2.core.adapter import RunFailure, TurnContext
from rb2.core.events import SubagentProgress


def _run_input(messages, thread_id="t1", run_id="r1") -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread_id, run_id=run_id, messages=messages, tools=[], context=[], state=None, forwarded_props=None
    )


def _ctx() -> TurnContext:
    return TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input([AguiUserMessage(id="u1", role="user", content="hi")])
    )


async def _collect(adapter, ctx):
    return [event async for event in adapter.stream(ctx)]


async def test_single_run_function_finalizes_like_before():
    """A one-run function still records that run's usage + memory (accumulate-from-empty)."""

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        agent = Agent(TestModel(), instructions="be brief")
        async with agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    ctx = _ctx()
    await _collect(PydanticFunctionAdapter(fn=fn), ctx)

    assert ctx.usage["output_tokens"] > 0
    assert len(ctx.llm_calls) == 1
    assert memory_full(ctx) is not None


async def test_multi_run_turn_accumulates_usage_and_takes_last_memory():
    """A fan-out function yields a result event per sub-run, then streams the final run.

    Usage and llm_calls sum across all three runs; memory is the streamed (last) run's history.
    """
    sub_agent = Agent(TestModel(), instructions="reviewer")
    final_agent = Agent(TestModel(custom_output_text="FINAL SYNTHESIS"), instructions="synthesizer")

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        # two non-streamed sub-runs (the fan-out), surfaced only as result events for accounting
        for _ in range(2):
            result = await sub_agent.run(user_input)
            yield AgentRunResultEvent(result=result)
        # the memory-defining run streams last
        async with final_agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    ctx = _ctx()
    await _collect(PydanticFunctionAdapter(fn=fn), ctx)

    # accumulate: one llm_call per run (2 sub-runs + 1 final), summed usage over all three
    assert len(ctx.llm_calls) == 3
    assert ctx.usage["requests"] == 3
    assert ctx.usage["output_tokens"] == sum(c["output_tokens"] for c in ctx.llm_calls)
    assert ctx.usage["output_tokens"] > 0

    # last-wins: memory is the synthesizer's history, containing its output, not the reviewers'
    memory = json.loads(memory_full(ctx))
    texts = [
        part.get("content")
        for message in memory
        for part in message.get("parts", [])
        if part.get("part_kind") == "text"
    ]
    assert "FINAL SYNTHESIS" in texts


async def test_passthrough_activity_events_reach_the_wire_and_usage_still_accounts():
    """A function may yield its own AG-UI events (a subagent-progress card, ADR 0009).

    The adapter forwards those ``ACTIVITY_*`` events verbatim inside the run lifecycle while the
    ``AgentRunResultEvent``s still drive usage accounting.
    """
    sub_agent = Agent(TestModel(), instructions="reviewer")
    final_agent = Agent(TestModel(custom_output_text="DONE"), instructions="synthesizer")

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        progress = SubagentProgress()
        progress.add("expert", "Expert reviews", status="in_progress")
        yield progress.snapshot()  # a raw AG-UI event, not a pydantic-ai native event

        result = await sub_agent.run(user_input)
        yield AgentRunResultEvent(result=result)
        yield progress.mark("expert", "completed", summary="2 sources")

        async with final_agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    ctx = _ctx()
    events = await _collect(PydanticFunctionAdapter(fn=fn), ctx)
    types = [e.type for e in events]

    # The passed-through activity events survive, bracketed by the run lifecycle.
    assert EventType.ACTIVITY_SNAPSHOT in types
    assert EventType.ACTIVITY_DELTA in types
    assert types[0] == EventType.RUN_STARTED
    assert types[-1] == EventType.RUN_FINISHED
    # Ordering: the snapshot precedes its delta.
    assert types.index(EventType.ACTIVITY_SNAPSHOT) < types.index(EventType.ACTIVITY_DELTA)

    # Usage still accounts both the sub-run and the final run.
    assert len(ctx.llm_calls) == 2
    assert ctx.usage["requests"] == 2


async def test_an_application_failure_keeps_its_code_on_the_run_error():
    """A function that fails with ``RunFailure`` ends the run with that code (ADR 0190)."""

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        raise RunFailure("**The service is down.** Try again later.", code="hostapp.model_unreachable")
        yield

    events = await _collect(PydanticFunctionAdapter(fn=fn), _ctx())

    error = next(event for event in events if event.type == EventType.RUN_ERROR)
    assert error.code == "hostapp.model_unreachable"
    assert error.message == "**The service is down.** Try again later."
