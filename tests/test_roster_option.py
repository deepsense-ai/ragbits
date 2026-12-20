"""``rb2.Roster`` and the ``roster=`` option: one value for an agent's extension roster, accepted
by ``app.agent``, ``app.add_agent`` and ``app.add_adapter`` in place of ``extensions=`` / ``rest=``."""

from __future__ import annotations

import pytest
import rb2
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from rb2.core.extension import ExtensionRoster

AGENT = Agent(TestModel())


async def handler(user_input):
    async with AGENT.run_stream_events(user_input) as events:
        async for event in events:
            yield event


def adapter(sdk: str = "direct"):
    from rb2.adapters.pydantic import PydanticFunctionAdapter

    return PydanticFunctionAdapter(handler, sdk=sdk)


def test_roster_constructors_reuse_the_extension_roster():
    assert rb2.Roster is ExtensionRoster
    assert rb2.Roster.only("skills", "memory") == ExtensionRoster(("skills", "memory"), "skip")
    assert rb2.Roster.first("skills") == ExtensionRoster(("skills",), "after")
    assert rb2.Roster.last("skills") == ExtensionRoster(("skills",), "before")
    assert rb2.Roster.only().declared
    with pytest.raises(ValueError, match="pinned twice"):
        rb2.Roster.only("skills", "skills")


@pytest.mark.parametrize(
    "register",
    [
        lambda app, **kw: app.agent(name="a", handler=handler, **kw),
        lambda app, **kw: app.agent(name="a", **kw)(handler),
        lambda app, **kw: app.add_agent(AGENT, name="a", **kw),
        lambda app, **kw: app.add_adapter(adapter("a"), **kw),
    ],
    ids=["agent-handler", "agent-decorator", "add_agent", "add_adapter"],
)
def test_every_registration_accepts_roster_and_matches_the_keywords(register):
    by_roster = rb2.create_app()
    register(by_roster, roster=rb2.Roster.only("skills", "memory"))
    by_keywords = rb2.create_app()
    register(by_keywords, extensions=["skills", "memory"], rest="skip")
    assert by_roster.agents()["a"].roster == by_keywords.agents()["a"].roster


@pytest.mark.parametrize("keywords", [{"extensions": ["skills"]}, {"rest": "skip"}])
def test_roster_and_keywords_together_are_refused_before_registration(keywords):
    app = rb2.create_app()
    roster = rb2.Roster.only("skills")
    with pytest.raises(TypeError, match="roster= or extensions=/rest="):
        app.agent(name="a", roster=roster, **keywords)
    with pytest.raises(TypeError, match="roster= or extensions=/rest="):
        app.add_agent(AGENT, name="b", roster=roster, **keywords)
    with pytest.raises(TypeError, match="roster= or extensions=/rest="):
        app.add_adapter(adapter("c"), roster=roster, **keywords)
    assert app.agents() == {}


def test_roster_must_be_a_roster():
    with pytest.raises(TypeError, match="rb2.Roster"):
        rb2.create_app().agent(name="a", handler=handler, roster=["skills"])  # type: ignore[arg-type]


def test_a_channel_override_inherits_the_roster_and_refuses_its_own():
    roster = rb2.Roster.only("skills")
    app = rb2.create_app().add_agent(AGENT, name="a", roster=roster)
    app.add_agent(AGENT, name="a", channel="slack")
    assert app.agents()["a"].roster == roster
    with pytest.raises(ValueError, match="takes the agent's roster"):
        app.agent(name="a", channel="teams", handler=handler, roster=roster)

    app.add_adapter(adapter(), roster=roster).add_adapter(adapter(), channel="slack")
    assert app.agents()["direct"].roster == roster
    with pytest.raises(ValueError, match="default adapter"):
        app.add_adapter(adapter(), channel="teams", roster=roster)
