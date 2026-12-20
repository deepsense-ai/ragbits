"""Per-channel agent handlers: a channel's turns go to its own handler, every other
channel's to the agent's default, and every handler is told which channel admitted the turn."""

from __future__ import annotations

import pytest
import rb2
from ag_ui.core import RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from rb2.core.adapter import TurnContext
from rb2.core.registration import ChannelRoutedAdapter, build_adapters_for

AGENT = Agent(TestModel(), instructions="be brief")


def recording(label: str, calls: list[tuple[str, str | None]]):
    async def handler(user_input, agui_history, agent_history, user_context, settings):
        calls.append((label, user_context.channel_id))
        async with AGENT.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    return handler


def turn(channel_id: str | None, memory: bytes | None = None) -> TurnContext:
    run_input = RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content="hi")],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input, channel_id=channel_id, memory=memory)


async def test_a_channel_handler_serves_its_channel_and_the_default_serves_the_rest():
    calls: list[tuple[str, str | None]] = []
    app = (
        rb2.create_app()
        .agent(name="travel", handler=recording("default", calls))
        .agent(name="travel", channel="slack", handler=recording("slack", calls))
    )
    adapter = build_adapters_for(app.agents())["travel"]

    for channel_id in ("slack", "web", None):
        [event async for event in adapter.stream(turn(channel_id))]

    assert adapter.sdk == "travel"
    assert calls == [("slack", "slack"), ("default", "web"), ("default", None)]


async def test_a_conversation_keeps_its_memory_across_channels():
    calls: list[tuple[str, str | None]] = []
    app = (
        rb2.create_app()
        .agent(name="travel", handler=recording("default", calls))
        .agent(name="travel", channel="slack", handler=recording("slack", calls))
    )
    adapter = build_adapters_for(app.agents())["travel"]

    first = turn("web")
    [event async for event in adapter.stream(first)]
    second = turn("slack", memory=memory_full(first))
    [event async for event in adapter.stream(second)]

    assert memory_full(second) is not None
    assert [label for label, _ in calls] == ["default", "slack"]


def test_an_agent_without_channel_handlers_is_served_by_its_own_adapter():
    app = rb2.create_app().agent(name="travel", handler=recording("default", []))
    assert not isinstance(build_adapters_for(app.agents())["travel"], ChannelRoutedAdapter)


def test_a_channel_handler_needs_the_agent_registered_first():
    with pytest.raises(ValueError, match="register it first"):
        rb2.create_app().agent(name="travel", channel="slack", handler=recording("slack", []))


@pytest.mark.parametrize(
    ("keywords", "refusal"),
    [
        ({"framework": "openai_agents"}, "cannot use"),
        ({"extensions": ["memory"]}, "takes the agent's extensions"),
        ({"rest": "skip"}, "takes the agent's extensions"),
        ({"rest": "after"}, "takes the agent's extensions"),
    ],
)
def test_a_channel_handler_takes_the_agents_framework_and_roster(keywords, refusal):
    app = rb2.create_app().agent(name="travel", handler=recording("default", []))
    with pytest.raises(ValueError, match=refusal):
        app.agent(name="travel", channel="slack", handler=recording("slack", []), **keywords)


def test_a_channel_has_one_handler_per_agent():
    app = (
        rb2.create_app()
        .agent(name="travel", handler=recording("default", []))
        .agent(name="travel", channel="slack", handler=recording("slack", []))
    )
    with pytest.raises(ValueError, match="already has a 'slack' handler"):
        app.agent(name="travel", channel="slack", handler=recording("again", []))


def test_ready_made_adapters_share_registration_order_rosters_and_channels():
    from rb2.adapters.pydantic import PydanticFunctionAdapter

    primary = PydanticFunctionAdapter(recording("default", []), sdk="direct")
    slack = PydanticFunctionAdapter(recording("slack", []), sdk="direct")
    app = rb2.create_app().agent(handler=recording("first", []), name="first")
    app.add_adapter(primary, rest="skip").add_adapter(slack, channel="slack")
    app.agent(handler=recording("last", []), name="last")
    assert list(app.agents()) == ["first", "direct", "last"]
    assert app.agents()["direct"].roster.rest == "skip"
    adapters = app.fastapi(extensions={}).state.configuration.adapters
    assert list(adapters) == ["first", "direct", "last"]
    assert adapters["direct"].adapter_for("web") is primary
    assert adapters["direct"].adapter_for("slack") is slack
    with pytest.raises(ValueError, match="already registered"):
        app.add_adapter(primary)
    with pytest.raises(ValueError, match="already registered"):
        app.agent(name="direct", handler=recording("collision", []))
    with pytest.raises(ValueError, match="default adapter"):
        app.add_adapter(slack, channel="web", rest="skip")


def test_fastapi_adapter_injection_preserves_other_agents_and_rejects_aliases():
    from rb2.adapters.pydantic import PydanticFunctionAdapter

    direct = PydanticFunctionAdapter(recording("direct", []), sdk="direct")
    app = rb2.create_app().agent(name="first", handler=recording("first", []))
    from rb2.core.extension import Extension, Server

    configured = []
    ext = Extension(
        id="observer", server=Server(configure=lambda owner: configured.append((owner, list(owner.agents()))))
    )
    built = app.fastapi(adapters={"direct": direct}, extensions={"observer": ext})
    assert configured == [(app, ["first", "direct"])]
    assert list(built.state.configuration.adapters) == ["first", "direct"]
    assert list(app.agents()) == ["first"]
    with pytest.raises(ValueError, match="adapter.sdk"):
        app.fastapi(adapters={"alias": direct}, extensions={})
    assert list(app.agents()) == ["first"]


def test_class_adapters_can_serve_distinct_agents_of_the_same_framework():
    from rb2.adapters.claude import ClaudeAgentAdapter
    from rb2.adapters.pi import PiAgentAdapter

    first = ClaudeAgentAdapter(model="test", sdk="one")
    second = ClaudeAgentAdapter(model="test", sdk="two")
    app = rb2.create_app().add_adapter(first).add_adapter(second)
    assert app.agents()["one"].framework == "claude_agent"
    assert app.fastapi(extensions={}).state.configuration.adapters == {"one": first, "two": second}
    with pytest.raises(ValueError, match="framework"):
        app.add_adapter(PiAgentAdapter(model="test", provider="test", sdk="one"), channel="slack")
    assert app.agents()["one"].by_channel == {}
    assert app.fastapi(extensions={}).state.configuration.adapters == {"one": first, "two": second}
