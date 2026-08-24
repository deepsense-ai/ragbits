"""Pydantic AI adapter tests over TestModel — real AG-UI event stream, no network, no DB."""

from __future__ import annotations

import json

from ag_ui.core import RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from rb2.adapters.pydantic import PydanticAgentAdapter
from rb2.core.adapter import TurnContext


def _run_input(messages, thread_id="t1", run_id="r1") -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread_id, run_id=run_id, messages=messages, tools=[], context=[], state=None, forwarded_props=None
    )


def _adapter() -> PydanticAgentAdapter:
    return PydanticAgentAdapter(agent=Agent(TestModel(), instructions="be brief"))


async def _collect(adapter, ctx):
    return [event async for event in adapter.stream(ctx)]


async def test_first_turn_streams_agui_events_and_produces_memory():
    adapter = _adapter()
    ctx = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input([AguiUserMessage(id="u1", role="user", content="hi")])
    )
    events = await _collect(adapter, ctx)
    types = [e.type.value for e in events]

    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"
    assert "TEXT_MESSAGE_CONTENT" in types
    assert any(t == "CUSTOM" and e.name == "ragbits.usage" for t, e in zip(types, events))

    # agent-native memory blob: a serialized ModelMessage list containing this turn
    assert memory_full(ctx) is not None
    memory = json.loads(memory_full(ctx))
    assert isinstance(memory, list) and len(memory) >= 2  # request + response
    assert ctx.usage["output_tokens"] > 0
    assert ctx.llm_calls and ctx.llm_calls[0]["model"] == "test"


async def test_second_turn_replays_memory_and_drops_frontend_history():
    adapter = _adapter()
    first = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input([AguiUserMessage(id="u1", role="user", content="hi")])
    )
    await _collect(adapter, first)

    # the frontend replays its full local history + the new message; the stored memory must win
    replayed_history = [
        AguiUserMessage(id="h-0", role="user", content="hi"),
        # (assistant echo omitted: ids differ from memory, so duplication would be silent otherwise)
        AguiUserMessage(id="u2", role="user", content="and again"),
    ]
    second = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input(replayed_history, run_id="r2"),
        memory=memory_full(first),
    )
    events = await _collect(adapter, second)
    assert [e.type.value for e in events][0] == "RUN_STARTED"

    memory = json.loads(memory_full(second))
    user_prompts = [
        part["content"]
        for message in memory
        for part in message.get("parts", [])
        if part.get("part_kind") == "user-prompt"
    ]
    # exactly the two real turns — the replayed "hi" from the frontend was dropped, not duplicated
    assert user_prompts == ["hi", "and again"]
