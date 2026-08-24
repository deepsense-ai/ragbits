"""``init_agent`` registration flow: the five-argument function contract, served over TestModel.

Covers the whole in-code registration path — decorator → registry → adapter-package resolution →
native-event translation → memory round-trip — without network or DB. The Pydantic case runs over
``TestModel``; the OpenAI case (which has no offline model) drives a hand-fed native-event sequence
plus a stub ``RunResultStreaming`` so the same registration → mapper → memory path is exercised.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import rb2
from ag_ui.core import RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from agents import RunResultStreaming
from agents.stream_events import RawResponsesStreamEvent
from memory_helpers import memory_full
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from rb2.core.adapter import TurnContext
from rb2.core.registration import (
    adapter_module,
    build_registered_adapters,
    clear_registry,
    installed_frameworks,
)


@pytest.fixture(autouse=True)
def clean_registry():
    clear_registry()
    yield
    clear_registry()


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

    @rb2.init_agent(name="test_agent")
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

    adapters = build_registered_adapters()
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
    @rb2.init_agent
    async def my_agent(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    assert "my_agent" in rb2.registered_agents()

    with pytest.raises(ValueError, match="already registered"):

        @rb2.init_agent(name="my_agent")
        async def other(user_input, agui_history, agent_history, user_context, settings):
            yield  # pragma: no cover


def _raw(**data) -> RawResponsesStreamEvent:
    """A native OpenAI stream event wrapping duck-typed data (the mapper reads it via getattr)."""
    return RawResponsesStreamEvent(data=SimpleNamespace(**data))


def _stub_result(input_list, response_id="resp_1", model="gpt-stub"):
    """A stand-in RunResultStreaming: the OpenAI SDK ships no offline model, so the adapter's
    post-drain finalisation (to_input_list / raw_responses / context_wrapper.usage) is stubbed.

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

    @rb2.init_agent(name="oa_agent", framework="openai_agents")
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

    adapters = build_registered_adapters()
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

    @rb2.init_agent(name="oa_forgetful", framework="openai_agents")
    async def serve_fn(user_input, agui_history, agent_history, user_context, settings):
        yield _raw(type="response.created", response=SimpleNamespace(id="resp_1", model="gpt-stub"))
        yield _raw(type="response.output_item.added", item=SimpleNamespace(id="msg_1", type="message"))
        yield _raw(type="response.output_text.delta", item_id="msg_1", delta="hello")
        yield _raw(type="response.output_item.done", item=SimpleNamespace(id="msg_1"))
        # NB: no `yield _stub_result(...)` — the handle is dropped.

    adapter = build_registered_adapters()["oa_forgetful"]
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


def test_default_agent_is_first_registration_when_env_unset(monkeypatch):
    monkeypatch.delenv("AGUI_AGENT", raising=False)
    from rb2.core.config import default_agent

    assert default_agent() == "pydantic_ai"  # nothing registered: the demo default

    @rb2.init_agent
    async def solo(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    assert default_agent() == "solo"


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
    @rb2.init_agent(name="orphan", framework="nope")
    async def orphan(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    with pytest.raises(ImportError, match="agent 'orphan'"):
        build_registered_adapters()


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
