"""``app.agent`` registration flow: named turn inputs and SDK streams, served offline.

Covers the whole in-code registration path — decorator → registry → adapter-package resolution →
native-event translation → memory round-trip — without network or DB. Pydantic AI runs over
``TestModel``. OpenAI uses both ``ScriptedModel`` and hand-fed native events.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import rb2
from ag_ui.core import RunAgentInput, TextMessageStartEvent
from ag_ui.core.types import UserMessage as AguiUserMessage
from agents import RunResultStreaming
from agents.stream_events import RawResponsesStreamEvent
from memory_helpers import memory_full
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from rb2.core.adapter import TurnContext
from rb2.core.registration import (
    adapter_module,
    build_adapters_for,
    installed_frameworks,
)


def _run_input(messages, run_id="r1", forwarded_props=None) -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id=run_id,
        messages=messages,
        tools=[],
        context=[],
        state=None,
        forwarded_props=forwarded_props,
    )


async def test_registered_function_streams_agui_events_and_round_trips_memory():
    agent = Agent(TestModel(), instructions="be brief")
    calls: list[dict] = []

    app = rb2.create_app()

    @app.agent(name="test_agent")
    async def serve_fn(user_input, agui_history, agent_history, user_context, settings):
        calls.append(
            {
                "user_input": user_input,
                "agui_history": agui_history,
                "agent_history": agent_history,
                "user_context": user_context,
                "settings": settings,
            }
        )
        async with agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    adapters = build_adapters_for(app.agents())
    assert set(adapters) == {"test_agent"}
    adapter = adapters["test_agent"]
    assert adapter.sdk == "test_agent"  # conversations pin to the registration name

    ctx = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input(
            [AguiUserMessage(id="u1", role="user", content="hi")],
            forwarded_props={"user_settings": {"tone": "brief"}},
        ),
    )
    events = [event async for event in adapter.stream(ctx)]
    types = [event.type.value for event in events]

    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"
    assert "TEXT_MESSAGE_CONTENT" in types
    assert any(t == "CUSTOM" and e.name == "ragbits.usage" for t, e in zip(types, events))
    assert memory_full(ctx) is not None
    assert ctx.usage["output_tokens"] > 0

    call = calls[0]
    assert call["user_input"] == "hi"
    assert call["agent_history"] == []
    assert [m.id for m in call["agui_history"]] == ["u1"]
    assert (call["user_context"].tenant_id, call["user_context"].conversation_id) == ("t", "c1")
    assert call["settings"] == {"tone": "brief"}

    # turn two: the stored blob comes back deserialized as native agent_history
    second = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input([AguiUserMessage(id="u2", role="user", content="again")], run_id="r2"),
        memory=memory_full(ctx),
    )
    [event async for event in adapter.stream(second)]
    assert len(calls[1]["agent_history"]) >= 2  # turn one's request + response


def test_bare_decorator_registers_under_function_name_and_rejects_duplicates():
    app = rb2.create_app()

    @app.agent
    async def my_agent(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    assert "my_agent" in app.agents()

    with pytest.raises(ValueError, match="already registered"):

        @app.agent(name="my_agent")
        async def other(user_input, agui_history, agent_history, user_context, settings):
            yield  # pragma: no cover


def _raw(**data) -> RawResponsesStreamEvent:
    """A native OpenAI stream event wrapping duck-typed data (the mapper reads it via getattr)."""
    return RawResponsesStreamEvent(data=SimpleNamespace(**data))


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize(
    ("framework", "adapter_name"),
    [
        ("pydantic_ai", "PydanticFunctionAdapter"),
        ("openai_agents", "OpenAIFunctionAdapter"),
        ("langgraph", "LangGraphFunctionAdapter"),
        ("ragbits", "RagbitsFunctionAdapter"),
    ],
)
async def test_closing_adapter_closes_the_short_handler_before_returning(framework, adapter_name, direct):
    app = rb2.create_app()
    closed = []

    async def answer(user_input, *, agent_history):
        try:
            assert user_input == "hi"
            assert agent_history == ({"messages": []} if framework == "langgraph" else [])
            if framework == "openai_agents":
                yield _raw(type="response.output_item.added", item=SimpleNamespace(id="msg", type="message"))
            elif framework == "ragbits":
                yield "hello"
            else:
                yield TextMessageStartEvent(message_id="msg", role="assistant")
            pytest.fail("closing a stream must not run the rest of the handler")
        finally:
            await asyncio.sleep(0)
            closed.append(framework)

    ctx = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input([AguiUserMessage(id="u1", role="user", content="hi")]),
    )
    if direct:
        adapter = getattr(adapter_module(framework), adapter_name)(fn=answer)
    else:
        app.agent(handler=answer, framework=framework)
        adapter = build_adapters_for(app.agents())["answer"]
    stream = adapter.stream(ctx)
    assert (await anext(stream)).type == "RUN_STARTED"
    assert (await anext(stream)).type == "TEXT_MESSAGE_START"
    await stream.aclose()
    assert closed == [framework]


async def test_handler_can_return_a_plain_async_iterator_but_not_a_coroutine():
    from rb2.adapters.pydantic import PydanticFunctionAdapter

    class Events:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    ctx = TurnContext(tenant_id="t", conversation_id="c", run_input=_run_input([]))
    adapter = PydanticFunctionAdapter(fn=Events)
    async with adapter.agent_stream(ctx, agent_history=[]) as events:
        assert [event async for event in events] == []

    invalid = PydanticFunctionAdapter(fn=lambda: asyncio.sleep(0), sdk="oops")
    with pytest.raises(TypeError, match="oops.*async iterator.*coroutine"):
        async with invalid.agent_stream(ctx, agent_history=[]):
            pytest.fail("invalid result reached the adapter")


async def test_openai_stream_run_keeps_real_sdk_memory_and_usage_across_turns():
    from agents import Agent as OpenAIAgent
    from agents import RunConfig, Runner
    from agents.testing import ModelStep, ScriptedModel, assistant_message
    from agents.usage import Usage
    from rb2.adapters.openai import build_input, stream_run

    model = ScriptedModel(
        [
            ModelStep(
                output=[assistant_message(text)],
                usage=Usage(requests=1, input_tokens=5, output_tokens=3, total_tokens=8),
            )
            for text in ("one", "two")
        ]
    )
    agent = OpenAIAgent(name="support", model=model)
    config = RunConfig(tracing_disabled=True)
    app = rb2.create_app()

    @app.agent(framework="openai_agents")
    def support(user_input, agent_history, user_context):
        items = build_input(user_input, user_context, agent_history=agent_history)
        assert items[:-1] == agent_history
        return stream_run(Runner.run_streamed(agent, items, run_config=config))

    adapter = build_adapters_for(app.agents())["support"]
    memory = None
    for text in ("first", "next"):
        ctx = TurnContext(
            tenant_id="t",
            conversation_id="c1",
            run_input=_run_input([AguiUserMessage(id=text, role="user", content=text)], run_id=text),
            memory=memory,
        )
        events = [event async for event in adapter.stream(ctx)]
        assert events[-1].type == "RUN_FINISHED"
        assert ctx.usage["output_tokens"] == 3 and len(ctx.llm_calls) == 1
        memory = memory_full(ctx)
    items = json.loads(memory)
    assert [item["role"] for item in items] == ["user", "assistant"] * 2
    assert [item["content"] for item in items[::2]] == ["first", "next"]


async def test_openai_stream_run_cancels_the_producer_before_closing_the_consumer():
    from rb2.adapters.openai import stream_run

    result = MagicMock(spec=RunResultStreaming)
    result.is_complete = False
    stopped = []

    async def events():
        try:
            yield "partial"
            pytest.fail("the stream should not be drained")
        finally:
            result.cancel.assert_called_once_with()
            stopped.append(True)

    result.stream_events.return_value = events()
    stream = stream_run(result)
    assert await anext(stream) == "partial"
    await stream.aclose()
    assert stopped == [True]


def _stub_result(input_list, response_id="resp_1", model="gpt-stub"):
    """Provide deterministic input items, responses and usage after a hand-fed event stream.

    MagicMock(spec=...) keeps ``isinstance(x, RunResultStreaming)`` true so the function adapter
    recognises the terminal handle the registered function yields.
    """
    usage = SimpleNamespace(
        input_tokens=5,
        output_tokens=7,
        total_tokens=12,
        requests=1,
        input_tokens_details=None,
        output_tokens_details=None,
    )
    raw_response = SimpleNamespace(
        usage=SimpleNamespace(input_tokens=5, output_tokens=7, total_tokens=12, input_tokens_details=None),
        response_id=response_id,
    )
    result = MagicMock(spec=RunResultStreaming)
    result.to_input_list.return_value = input_list
    result.raw_responses = [raw_response]
    result.context_wrapper = SimpleNamespace(usage=usage)
    return result


async def test_registered_openai_function_streams_agui_events_and_round_trips_memory():
    calls: list[dict] = []

    app = rb2.create_app()

    @app.agent(name="oa_agent", framework="openai_agents")
    async def serve_fn(user_input, agui_history, agent_history, user_context, settings):
        calls.append(
            {
                "user_input": user_input,
                "agui_history": agui_history,
                "agent_history": agent_history,
                "user_context": user_context,
                "settings": settings,
            }
        )
        # The whole updated input-item list is what the SDK's result.to_input_list() would return:
        # prior history + this turn's user message + the assistant reply.
        updated = [*agent_history, {"role": "user", "content": user_input}, {"role": "assistant", "content": "hello"}]
        # Emit a minimal native stream: a response.created (so the mapper sniffs the model) then a
        # single message block streamed as one text delta.
        yield _raw(type="response.created", response=SimpleNamespace(id="resp_1", model="gpt-stub"))
        yield _raw(type="response.output_item.added", item=SimpleNamespace(id="msg_1", type="message"))
        yield _raw(type="response.output_text.delta", item_id="msg_1", delta="hello")
        yield _raw(type="response.output_item.done", item=SimpleNamespace(id="msg_1"))
        # Terminal: hand the adapter the result handle to finalise memory/usage from.
        yield _stub_result(updated)

    adapters = build_adapters_for(app.agents())
    assert set(adapters) == {"oa_agent"}
    adapter = adapters["oa_agent"]
    assert adapter.sdk == "oa_agent"  # conversations pin to the registration name

    ctx = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input(
            [AguiUserMessage(id="u1", role="user", content="hi")],
            forwarded_props={"user_settings": {"tone": "brief"}},
        ),
    )
    events = [event async for event in adapter.stream(ctx)]
    types = [event.type.value for event in events]

    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"
    assert "TEXT_MESSAGE_CONTENT" in types
    assert any(t == "CUSTOM" and e.name == "ragbits.usage" for t, e in zip(types, events))
    assert memory_full(ctx) is not None
    assert ctx.provider == "openai"
    assert ctx.model == "gpt-stub"  # sniffed off response.created, not a configured model
    assert ctx.usage["output_tokens"] == 7
    assert ctx.llm_calls[0]["model"] == "gpt-stub"  # per-response attribution

    call = calls[0]
    assert call["user_input"] == "hi"
    assert call["agent_history"] == []  # OpenAI native memory is the input-item list, [] on turn one
    assert [m.id for m in call["agui_history"]] == ["u1"]
    assert (call["user_context"].tenant_id, call["user_context"].conversation_id) == ("t", "c1")
    assert call["settings"] == {"tone": "brief"}

    # turn two: the stored blob comes back deserialized as the native input-item list
    second = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input([AguiUserMessage(id="u2", role="user", content="again")], run_id="r2"),
        memory=memory_full(ctx),
    )
    [event async for event in adapter.stream(second)]
    assert calls[1]["agent_history"] == json.loads(memory_full(ctx))  # turn one's items, decoded
    assert len(calls[1]["agent_history"]) >= 2  # turn one's user + assistant items


async def test_openai_function_without_a_yielded_result_handle_warns_and_loses_memory(caplog):
    """The contract requires the function to terminate by yielding its RunResultStreaming handle.
    If it forgets, the reply still streams but memory/usage can't be harvested — the conversation
    would silently forget the exchange, so the adapter must at least log a loud warning."""

    app = rb2.create_app()

    @app.agent(name="oa_forgetful", framework="openai_agents")
    async def serve_fn(user_input, agui_history, agent_history, user_context, settings):
        yield _raw(type="response.created", response=SimpleNamespace(id="resp_1", model="gpt-stub"))
        yield _raw(type="response.output_item.added", item=SimpleNamespace(id="msg_1", type="message"))
        yield _raw(type="response.output_text.delta", item_id="msg_1", delta="hello")
        yield _raw(type="response.output_item.done", item=SimpleNamespace(id="msg_1"))
        # NB: no `yield _stub_result(...)` — the handle is dropped.

    adapter = build_adapters_for(app.agents())["oa_forgetful"]
    ctx = TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input([AguiUserMessage(id="u1", role="user", content="hi")]),
    )
    with caplog.at_level("WARNING", logger="serve"):
        events = [event async for event in adapter.stream(ctx)]

    # The reply still streamed and the turn finished cleanly...
    types = [event.type.value for event in events]
    assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED"
    assert "TEXT_MESSAGE_CONTENT" in types
    # ...but memory/usage are lost, and that loss is logged rather than silent.
    assert memory_full(ctx) is None
    assert ctx.usage == {}
    assert any("without yielding its RunResultStreaming handle" in r.message for r in caplog.records)


# --- resolving a framework id to its adapter distribution -----------------------------------------


def test_every_in_tree_adapter_resolves_through_its_entry_point():
    """The entry-point group is the whole contract now — there is no import path to fall back on."""
    assert set(installed_frameworks()) >= {
        "claude_agent",
        "openai_agents",
        "pydantic_ai",
        "ragbits",
        "ragbits_chat",
    }
    for framework in installed_frameworks():
        assert callable(adapter_module(framework).build_adapter), framework


def test_an_unknown_framework_names_the_group_and_what_is_installed():
    """A misspelled id is the common case, so the failure has to show the ids that do exist.

    It used to surface as "No module named 'rb2.adapters'" — the chained cause of the removed
    namespace-package fallback — which pointed at core rather than at the caller's typo.
    """
    with pytest.raises(ImportError) as exc_info:
        adapter_module("pydantic")

    message = str(exc_info.value)
    assert "rb2.adapters" in message
    assert "pydantic_ai" in message, message
    assert exc_info.value.__cause__ is None, "the failure stands on its own now"


def test_an_agent_registered_for_a_missing_framework_is_named_in_the_failure():
    app = rb2.create_app()

    @app.agent(name="orphan", framework="nope")
    async def orphan(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    with pytest.raises(ImportError, match="agent 'orphan'"):
        build_adapters_for(app.agents())


def test_adapter_module_refuses_two_distributions_claiming_one_framework(monkeypatch):
    """Two distributions declaring the same framework id is refused, not resolved arbitrarily.

    Entry-point iteration order follows metadata scan order, so taking the first would take an
    arbitrary one — and the symptom (the wrong adapter serving an agent) surfaces nowhere near the
    cause. Same-target duplicates are a shadowed install, not a conflict, and must still resolve.
    """
    from importlib.metadata import EntryPoint

    from rb2.core import registration

    def _entry_points(eps):
        return lambda **kwargs: eps

    conflicting = [
        EntryPoint("pydantic_ai", "rb2.adapters.pydantic", registration.ADAPTER_GROUP),
        EntryPoint("pydantic_ai", "some_forked_adapter", registration.ADAPTER_GROUP),
    ]
    monkeypatch.setattr(registration.importlib.metadata, "entry_points", _entry_points(conflicting))
    with pytest.raises(ImportError, match="declared by more than one adapter distribution"):
        registration.adapter_module("pydantic_ai")

    shadowed = [
        EntryPoint("pydantic_ai", "rb2.adapters.pydantic", registration.ADAPTER_GROUP),
        EntryPoint("pydantic_ai", "rb2.adapters.pydantic", registration.ADAPTER_GROUP),
    ]
    monkeypatch.setattr(registration.importlib.metadata, "entry_points", _entry_points(shadowed))
    assert registration.adapter_module("pydantic_ai").__name__ == "rb2.adapters.pydantic"
