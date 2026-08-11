"""Every function adapter delivers settings through the same seam: ``settings_for(ctx)``.

The `rb2-settings` extension does the whole job in ``before_turn`` — it reads the stored answers,
reads the client's forwarded ones, validates *both* against the declared form, merges them with the
forwarded half winning, and publishes the result on ``ctx.extras``. ``settings_for`` hands an adapter
that finished answer.

An adapter that reads ``user_settings(run_input)`` instead is not a smaller version of that; it is a
different answer. It drops every stored value (so a user who saved through the panel is served as if
they never had) and it takes the client's raw JSON unvalidated (so the undeclared keys and wrong
types the extension exists to refuse reach the agent's prompt anyway). Every function adapter
shipped that way at some point, which is why this is a shared contract test rather than a note in
each adapter's own file: the bug is one an adapter has to opt *out* of, and it is invisible from
inside the adapter under test. An adapter package added later joins this file, not its own.

Each case therefore publishes settings on ``ctx.extras`` **and** forwards a contradictory payload on
``forwardedProps``, then asserts the function was handed the published one.
"""

from __future__ import annotations

from typing import Any

import pytest
from ag_ui.core import RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from rb2.serve.agents.base import TurnContext
from rb2.serve.registration import SETTINGS_EXTRA_KEY

#: What the extension published for this turn — already merged and already validated.
PUBLISHED = {"style": "detailed", "nickname": "Ada"}
#: What the client sent raw. Contradicts the above on a declared field and adds an undeclared one,
#: so an adapter reading this instead fails on both counts at once.
FORWARDED_RAW = {"style": "concise", "undeclared": {"anything": "at all"}}


def _run_input() -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content="hi")],
        tools=[],
        context=[],
        state=None,
        forwarded_props={"user_settings": FORWARDED_RAW},
    )


def _ctx() -> TurnContext:
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input())
    ctx.extras[SETTINGS_EXTRA_KEY] = {"values": PUBLISHED}
    return ctx


def _capturing_function(seen: dict) -> Any:
    """A registered function that records its ``settings`` into ``seen`` and yields nothing else."""

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        seen["settings"] = settings
        return
        yield  # pragma: no cover — makes this an async generator without emitting an event

    return fn


async def _settings_handed_to(adapter_class, ctx: TurnContext | None = None) -> Any:
    """Drive one turn far enough to capture the ``settings`` argument, whatever else it does."""
    seen: dict = {}
    adapter = adapter_class(fn=_capturing_function(seen))
    async for _ in adapter.stream(ctx if ctx is not None else _ctx()):
        pass
    return seen.get("settings")


async def test_ragbits_function_adapter_is_handed_the_published_settings():
    from rb2.adapters.ragbits import RagbitsFunctionAdapter

    assert await _settings_handed_to(RagbitsFunctionAdapter) == PUBLISHED


async def test_pydantic_function_adapter_is_handed_the_published_settings():
    from rb2.adapters.pydantic import PydanticFunctionAdapter

    assert await _settings_handed_to(PydanticFunctionAdapter) == PUBLISHED


async def test_openai_function_adapter_is_handed_the_published_settings():
    pytest.importorskip("agents", reason="the OpenAI Agents SDK is an optional extra")
    from rb2.adapters.openai import OpenAIFunctionAdapter

    assert await _settings_handed_to(OpenAIFunctionAdapter) == PUBLISHED


async def test_an_adapter_falls_back_to_the_raw_payload_only_when_nothing_was_published():
    """No settings extension installed means no declared form, so there is nothing to validate
    against and the client's payload is the only answer there is — which is also what v1 did. The
    fallback is why publishing must not silently fail: an empty ``extras`` is indistinguishable from
    an uninstalled extension, and lands here."""
    from rb2.adapters.pydantic import PydanticFunctionAdapter
    from rb2.adapters.ragbits import RagbitsFunctionAdapter

    def bare() -> TurnContext:
        return TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input())  # no extras

    assert await _settings_handed_to(PydanticFunctionAdapter, bare()) == FORWARDED_RAW
    assert await _settings_handed_to(RagbitsFunctionAdapter, bare()) == FORWARDED_RAW
