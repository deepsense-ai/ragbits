"""Ragbits v1 ``ChatInterface`` adapter tests — the application-level compatibility path.

These drive **real** ``ChatInterface`` subclasses (so v1's own ``with_chat_metadata`` wrapper, state
signing and response models are all in play) through ``RagbitsChatAdapter``, and assert the wire
events plus the three things a v1 app silently depends on: its response types reaching the UI, its
``ChatContext.state`` surviving to the next turn, and the conversation history growing.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncGenerator

import pytest
from ag_ui.core import EventType, RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import (
    ChatContext,
    ChunkedContent,
    ChunkedContentResponse,
    LiveUpdateType,
)
from ragbits.chat.interface.ui_customization import HeaderCustomization, UICustomization
from rb2.adapters.ragbits import RagbitsChatAdapter, serve_chat_interface
from rb2.adapters.ragbits.chat_interface import (
    MAX_CHUNKED_BYTES,
    MAX_CHUNKS_PER_FILE,
    MAX_CONCURRENT_CHUNKED,
    MAX_REFUSED_TRACKED,
    ChatResponseMapper,
)
from rb2.adapters.ragbits.state import EXTENSION_ID, _StateHooks
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext, memory_outcome_of
from rb2.core.artifacts import ArtifactSink, reset_artifact_sink, set_artifact_sink
from rb2.core.events import ARTIFACT_EVENT
from rb2.core.extension import ServerContext


def _run_input(text: str = "hi") -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content=text)],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )


def _ctx(memory: bytes | None = None, state: dict | None = None, text: str = "hi") -> TurnContext:
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(text), memory=memory)
    if state is not None:
        # what the ragbits_chat extension's before_turn hook leaves for the adapter
        ctx.extras[EXTENSION_ID] = {"state": state}
    return ctx


async def _collect(interface_cls, ctx) -> list:
    adapter = RagbitsChatAdapter(interface=interface_cls())
    return [event async for event in adapter.stream(ctx)]


def _custom(events: list, name: str) -> dict:
    return next(e for e in events if e.type == EventType.CUSTOM and e.name == name).value


class Echo(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_text_response("you said: ")
        yield self.create_text_response(message)


async def test_text_streams_as_one_assistant_block_and_lands_in_memory():
    ctx = _ctx()
    events = await _collect(Echo, ctx)

    assert [e.type for e in events] == [
        EventType.RUN_STARTED,
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_END,
        EventType.RUN_FINISHED,
    ]
    # a ChatInterface never hands a history back — the adapter appends the exchange itself
    assert json.loads(memory_full(ctx)) == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "you said: hi"},
    ]
    assert ctx.memory_outcome.stamp.sdk == "ragbits_chat"


async def test_the_interface_receives_the_stored_history_and_only_the_new_message():
    seen: dict = {}

    class Recorder(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["message"] = message
            seen["history"] = list(history)
            yield self.create_text_response("ok")

    prior = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "sure"}]
    ctx = _ctx(memory=json.dumps(prior).encode())
    await _collect(Recorder, ctx)

    assert seen["history"] == prior
    assert seen["message"] == "hi"
    # only the turn's own exchange is journalled, not the whole history again
    assert [json.loads(entry) for entry in ctx.memory_outcome.entries] == [
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    ]


class Sourced(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_reference(title="RFC 1", content="the spec", url="https://example.test/1")
        yield self.create_image_response("img-1", "https://example.test/i.png")
        yield self.create_text_response("see above")
        yield self.create_followup_messages(["and then?", "why?"])


async def test_v1_response_types_map_onto_the_events_the_frontend_already_renders():
    events = await _collect(Sourced, _ctx())

    assert _custom(events, "ragbits.reference") == {
        "title": "RFC 1",
        "content": "the spec",
        "url": "https://example.test/1",
    }
    assert _custom(events, "ragbits.image") == {"id": "img-1", "url": "https://example.test/i.png"}
    assert _custom(events, "ragbits.followup_messages") == {"messages": ["and then?", "why?"]}


class Working(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_live_update("step-1", LiveUpdateType.START, "Searching", "the knowledge base")
        yield self.create_live_update("step-1", LiveUpdateType.FINISH, "Searching", "3 hits")
        yield self.create_text_response("done")


async def test_live_updates_build_one_progress_card_that_flips_in_place():
    events = await _collect(Working, _ctx())

    snapshot = next(e for e in events if e.type == EventType.ACTIVITY_SNAPSHOT)
    delta = next(e for e in events if e.type == EventType.ACTIVITY_DELTA)
    assert snapshot.content["subagents"][0]["label"] == "Searching"
    assert snapshot.content["subagents"][0]["status"] == "in_progress"
    # same id => the card is patched, not duplicated
    assert delta.message_id == snapshot.message_id
    assert {"op": "replace", "path": "/subagents/0/status", "value": "completed"} in delta.patch


class Stateful(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        seen = context.state.get("seen", 0)
        yield self.create_text_response(f"seen={seen}")
        yield self.create_state_update({"seen": seen + 1})


async def test_state_round_trips_through_the_extension_scratch():
    """v1 keeps state on the client; here the server does — the adapter is what fills it in."""
    first = _ctx(state={})
    await _collect(Stateful, first)
    assert first.extras[EXTENSION_ID]["new_state"] == {"seen": 1}

    # the extension commits that, and hands it back on the next turn
    second = _ctx(state=first.extras[EXTENSION_ID]["new_state"])
    events = await _collect(Stateful, second)
    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "seen=1"
    assert second.extras[EXTENSION_ID]["new_state"] == {"seen": 2}


class Forged(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.chat.interface.types import StateUpdate, StateUpdateResponse

        yield self.create_text_response("ok")
        yield StateUpdateResponse(content=StateUpdate(state={"admin": True}, signature="not-a-signature"))


async def test_unsigned_state_is_refused(caplog):
    """The signature cannot fail for an honest interface — which is why a failure is worth refusing."""
    ctx = _ctx(state={})
    with caplog.at_level("WARNING", logger="serve"):
        await _collect(Forged, ctx)

    assert "new_state" not in ctx.extras[EXTENSION_ID]
    assert "signature does not verify" in caplog.text


class Custom(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.chat.interface.types import ChatResponse, ResponseContent

        class ChartContent(ResponseContent):
            labels: list[str]

            def get_type(self) -> str:
                return "chart_data"

        class ChartResponse(ChatResponse[ChartContent]):
            pass

        yield ChartResponse(content=ChartContent(labels=["Q1", "Q2"]))


async def test_an_app_defined_response_type_is_forwarded_not_dropped():
    """v1 lets apps define their own content types; dispatch is on get_type() so they survive."""
    events = await _collect(Custom, _ctx())

    assert _custom(events, "ragbits.chart_data") == {"labels": ["Q1", "Q2"]}


class Reporting(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.core.llms.base import Usage, UsageItem

        yield self.create_text_response("ok")
        yield self.create_usage_response(
            Usage(
                requests=[
                    UsageItem(
                        model="gpt-4o-mini",
                        prompt_tokens=10,
                        completion_tokens=4,
                        total_tokens=14,
                        estimated_cost=0.001,
                    )
                ]
            )
        )


async def test_usage_reaches_both_the_ui_event_and_the_turn_record():
    ctx = _ctx()
    events = await _collect(Reporting, ctx)

    assert _custom(events, "ragbits.usage")["usage"]["gpt-4o-mini"]["total_tokens"] == 14
    assert ctx.usage["total_tokens"] == 14
    assert ctx.model == "gpt-4o-mini"
    assert len(ctx.llm_calls) == 1


class Failing(ChatInterface):
    """Reports a failure mid-stream, then keeps going — legal in v1, where ErrorResponse is just
    another response type and the app may recover."""

    kept_streaming = False

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.chat.interface.types import ErrorContent, ErrorResponse

        yield self.create_text_response("starting")
        yield ErrorResponse(content=ErrorContent(message="the vector store is unreachable"))
        type(self).kept_streaming = True
        yield self.create_text_response("...and here is more")


async def test_an_error_response_closes_the_text_block_before_reporting():
    Failing.kept_streaming = False
    events = await _collect(Failing, _ctx())

    types = [e.type for e in events]
    assert types.index(EventType.TEXT_MESSAGE_END) < types.index(EventType.RUN_ERROR)
    assert next(e for e in events if e.type == EventType.RUN_ERROR).message == "the vector store is unreachable"


async def test_run_error_is_terminal_and_ends_the_turn():
    """AG-UI's RUN_ERROR ends the run, so nothing may follow it.

    A trailing RUN_FINISHED would reset the frontend's conversation status from `error` straight
    back to `idle` (``reducer.ts``), making a failed turn read as a successful one.
    """
    Failing.kept_streaming = False
    ctx = _ctx()
    events = await _collect(Failing, ctx)

    types = [e.type for e in events]
    assert types[-1] == EventType.RUN_ERROR
    assert EventType.RUN_FINISHED not in types
    # the interface's generator is abandoned at the error, so its later responses never run
    assert Failing.kept_streaming is False


async def test_a_failed_turn_stores_no_memory():
    """The partial reply must not become the conversation's memory: the next turn would be told the
    exchange completed. Same outcome as an exception escaping chat()."""
    ctx = _ctx(memory=json.dumps([{"role": "user", "content": "earlier"}]).encode())
    await _collect(Failing, ctx)

    # nothing ran that produced a history: the adapter sets no outcome at all, and the canonical
    # reader (what the app itself uses) resolves that to NOTHING_RAN
    assert memory_outcome_of(ctx) == NoMemory(reason=NoMemoryReason.NOTHING_RAN)


async def test_a_failed_turn_records_an_error_status_without_the_message():
    """A turn that ended on the interface's ErrorResponse is a failed turn in the usage row, the
    same as one whose exception escaped chat(); the message stays out of the durable record."""
    ctx = _ctx()
    await _collect(Failing, ctx)

    assert ctx.usage["status"] == "error"
    assert ctx.usage["error"] == "ErrorResponse"
    assert "unreachable" not in json.dumps(ctx.usage)


class Interrupted(ChatInterface):
    """Streams a partial reply, then blocks until the consumer cancels the turn."""

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_text_response("partial ")
        await asyncio.Event().wait()


async def test_a_cancelled_turn_keeps_the_users_message_but_not_the_reply():
    """A stop or a reload mid-reply must not make the next turn deny a message the replay shows
    (amended). The interrupted reply is not stored: the exchange did not complete."""
    prior = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "sure"}]
    ctx = _ctx(memory=json.dumps(prior).encode(), text="guide me")
    adapter = RagbitsChatAdapter(interface=Interrupted())

    async def consume() -> None:
        async for _ in adapter.stream(ctx):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert json.loads(memory_full(ctx)) == [*prior, {"role": "user", "content": "guide me"}]
    assert [json.loads(entry) for entry in ctx.memory_outcome.entries] == [[{"role": "user", "content": "guide me"}]]


class SettlesThenStalls(ChatInterface):
    """Settles its state first, then blocks until the consumer cancels the turn."""

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_state_update({"settled": True})
        yield self.create_text_response("partial ")
        await asyncio.Event().wait()


async def test_a_cancelled_turn_keeps_the_state_the_interface_already_streamed():
    """A resume that settles which confirmations it decided before running them must not have that
    undone by a reload mid-reply, or a stale card could run an executed call again."""
    ctx = _ctx(state={"settled": False}, text="book it")
    adapter = RagbitsChatAdapter(interface=SettlesThenStalls())

    async def consume() -> None:
        async for _ in adapter.stream(ctx):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert ctx.extras[EXTENSION_ID]["new_state"] == {"settled": True}


async def test_a_turn_closed_at_a_yield_keeps_the_users_message_too():
    """The runtime's ``aclose()`` reaches the adapter as GeneratorExit at a yield, not as
    CancelledError at an await — both are the same stop."""
    ctx = _ctx(text="guide me")
    stream = RagbitsChatAdapter(interface=Interrupted()).stream(ctx)
    async for event in stream:
        if event.type == EventType.TEXT_MESSAGE_CONTENT:
            break
    await stream.aclose()

    assert json.loads(memory_full(ctx)) == [{"role": "user", "content": "guide me"}]


# --- mounting ------------------------------------------------------------------------------------


class Branded(ChatInterface):
    ui_customization = UICustomization(
        header=HeaderCustomization(title="Knowledge Desk"),
        welcome_message="Ask me about the docs.",
        starter_questions=["What is ragbits?"],
    )

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_text_response("ok")


async def test_serve_chat_interface_registers_the_agent_and_mirrors_the_v1_ui_config():
    import rb2
    from rb2.web import WebChannel

    app = rb2.create_app().add_channel(WebChannel())  # added first: the adapter configures it
    serve_chat_interface(app, Branded, name="desk")

    registration = app.agents()["desk"]
    assert registration.framework == "ragbits_chat"
    assert isinstance(registration.adapter, RagbitsChatAdapter)
    ui = app.channel("web").ui
    assert ui.welcome_title == "Knowledge Desk"
    assert ui.welcome_message == "Ask me about the docs."
    assert ui.conversation_starters == ["What is ragbits?"]
    # The chat header too, not only the empty state: unset, `UIConfig.to_payload` would derive a
    # title from the name the launcher serves this agent under and overwrite the declared one.
    assert ui.title == "Knowledge Desk"


async def test_without_a_web_channel_the_v1_ui_config_is_not_served_and_says_so(caplog):
    """A channel is only there when the main file adds it: the adapter adds none, and
    warns rather than drop the interface's ui_customization silently."""
    import rb2

    app = rb2.create_app()
    with caplog.at_level("WARNING", logger="serve"):
        serve_chat_interface(app, Branded, name="desk")
    assert app.channels() == {}
    assert "ui_customization is not served" in caplog.text


async def test_a_v1_history_persistence_strategy_is_staged_as_an_export():
    """It is not a second source of truth — the extension runs it *after* the turn commits, so it
    can never describe a turn ragbits itself dropped."""
    from ragbits.chat.persistence.base import HistoryPersistenceStrategy

    saved: list[dict] = []

    class _Strategy(HistoryPersistenceStrategy):
        async def save_interaction(self, message, response, extra_responses, context, timestamp) -> None:
            saved.append({"message": message, "response": response, "extra": extra_responses})

    class Persisting(ChatInterface):
        history_persistence = _Strategy()

        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            yield self.create_text_response("ok")
            yield self.create_reference(title="RFC 1", content="the spec")

    import rb2

    app = rb2.create_app()
    adapter = serve_chat_interface(app, Persisting, name="persisting")
    # v1's own wrapper calls save_interaction pre-commit, in a `finally`. Mounting takes the
    # strategy off the interface so it cannot fire twice.
    assert adapter.interface.history_persistence is None
    assert adapter.history_persistence is not None

    ctx = _ctx()
    [event async for event in adapter.stream(ctx)]

    # staged, not yet run: the export waits for the commit
    export = ctx.extras[EXTENSION_ID]["export"]
    assert export["message"] == "hi"
    assert export["response"] == "ok"
    assert [r.content.get_type() for r in export["extra_responses"]] == ["reference"]
    assert saved == []

    await _StateHooks().after_commit(ctx, 0, None)
    assert saved == [{"message": "hi", "response": "ok", "extra": export["extra_responses"]}]


async def test_an_interface_without_history_persistence_stages_nothing():
    ctx = _ctx()
    await _collect(Echo, ctx)

    assert "export" not in ctx.extras.get(EXTENSION_ID, {})


async def test_user_settings_and_timezone_reach_the_interface():
    """v1's client puts both in the chat context; an app reads its settings form and any
    time-relative answer off them."""
    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["settings"] = context.user_settings
            seen["timezone"] = context.timezone
            yield self.create_text_response("ok")

    run_input = _run_input().model_copy(
        update={"forwarded_props": {"user_settings": {"tone": "brief"}, "timezone": "Europe/Warsaw"}}
    )
    await _collect(Aware, TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input))

    assert seen["settings"] == {"tone": "brief"}
    assert seen["timezone"] == "Europe/Warsaw"


async def test_settings_the_user_saved_reach_the_interface():
    """On v2 the values live server-side, so they arrive with no client involvement
    at all — where v1 relied on the browser resending them every request."""
    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["settings"] = context.user_settings
            yield self.create_text_response("ok")

    ctx = _ctx()
    # what the rb2-settings extension's before_turn hook leaves for the turn
    ctx.extras["settings"] = {"values": {"style": "detailed", "extended_reasoning": True}}
    await _collect(Aware, ctx)

    assert seen["settings"] == {"style": "detailed", "extended_reasoning": True}


async def test_v1_roles_exclude_identity_provider_groups():
    """An IdP group named like a privileged role remains context, never authority."""
    from rb2.serve.identity import Principal

    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["user"] = context.user
            yield self.create_text_response("ok")

    ctx = _ctx()
    ctx.principal = Principal(
        user_id="u1",
        tenant_key="t",
        email="a@b.c",
        groups=["google-drive", "hr@x.com"],
        roles=["reader"],
    )
    await _collect(Aware, ctx)

    user = seen["user"]
    assert user is not None
    assert user.roles == ["reader"]
    assert user.metadata["groups"] == ["google-drive", "hr@x.com"]
    assert user.email == "a@b.c"


async def test_a_user_with_no_groups_still_says_so_rather_than_saying_nothing():
    """`metadata["groups"]` is set even when empty, so an app can tell "ragbits filled this in and
    there are no groups" apart from "nothing filled this in"."""
    from rb2.serve.identity import Principal

    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["user"] = context.user
            yield self.create_text_response("ok")

    ctx = _ctx()
    ctx.principal = Principal(user_id="u1", tenant_key="t", email=None, groups=[])
    await _collect(Aware, ctx)

    assert seen["user"].metadata["groups"] == []
    assert seen["user"].roles == []


async def test_an_unauthenticated_turn_has_no_v1_user_at_all():
    """No principal is not "a user with no groups" — a v1 app's `if context.user` guard has to keep
    distinguishing them, or an anonymous turn reads as an authenticated one holding nothing."""
    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["user"] = context.user
            yield self.create_text_response("ok")

    await _collect(Aware, _ctx())  # _ctx() sets no principal

    assert seen["user"] is None


async def test_the_adapter_passes_through_what_the_extension_published():
    """The stored/forwarded merge belongs to the rb2-settings extension, which is the only side
    holding the declared form to validate both halves against — so by the time the adapter reads it,
    the forwarded override has already been applied *and checked*. This asserts the pass-through;
    that forwarded wins is asserted where it now happens, in `test_settings_api`.

    (It used to be merged here, which is exactly how raw client JSON reached the prompt.)"""
    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["settings"] = context.user_settings
            yield self.create_text_response("ok")

    run_input = _run_input().model_copy(update={"forwarded_props": {"user_settings": {"style": "ignored-here"}}})
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input)
    # what before_turn leaves behind: already merged, already validated
    ctx.extras["settings"] = {"values": {"style": "concise", "extended_reasoning": True}}
    await _collect(Aware, ctx)

    assert seen["settings"] == {"style": "concise", "extended_reasoning": True}


async def test_no_settings_extension_means_no_settings():
    """Degrades to empty rather than raising — the extension is optional."""
    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["settings"] = context.user_settings
            yield self.create_text_response("ok")

    await _collect(Aware, _ctx())

    assert seen["settings"] == {}


async def test_a_bad_timezone_costs_the_turn_its_timezone_not_the_turn(caplog):
    """It comes from the client, so v1's IANA validator is the boundary — and rejecting the whole
    run over it would be a denial-of-service on one bad browser value."""
    seen: dict = {}

    class Aware(ChatInterface):
        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            seen["timezone"] = context.timezone
            yield self.create_text_response("ok")

    run_input = _run_input().model_copy(update={"forwarded_props": {"timezone": "Mars/Olympus_Mons"}})
    with caplog.at_level("WARNING", logger="serve"):
        await _collect(Aware, TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input))

    assert seen["timezone"] is None
    assert "invalid timezone" in caplog.text


async def test_v1_feedback_config_and_save_feedback_are_bridged_onto_ragbits_feedback(db):
    """rb2-feedback stays the store of record; the v1 app is *notified* so its own analytics keep
    receiving what they did on v1."""
    import rb2
    from ragbits.chat.interface.forms import FeedbackConfig
    from rb2.feedback import FeedbackRequest

    received: list[tuple] = []

    class Rated(Branded):
        feedback_config = FeedbackConfig(like_enabled=True, dislike_enabled=False)

        async def save_feedback(self, message_id, feedback, payload=None) -> None:
            received.append((message_id, feedback.value, payload))

    app = rb2.create_app()
    serve_chat_interface(app, Rated, name="rated")

    extension = app._resolve_extensions()["feedback"]
    extension.configure(app)
    config = extension.config()
    assert config["like"]["enabled"] is True
    assert config["dislike"]["enabled"] is False
    # the reason vocabulary still comes from rb2-feedback, which validates it
    assert "incorrect" in config["categories"]

    ctx = ServerContext(extension_id=extension.id, db=db, runtime=None, background_tasks=set())
    async with extension.lifespan(ctx) as state:
        (sink,) = state.sinks
    await sink(FeedbackRequest(conversation_id="c1", message_id="m1", rating="down", comment="wrong"), None)
    assert received == [("m1", "dislike", {"category": None, "comment": "wrong"})]


async def test_an_interface_that_never_configured_feedback_keeps_ragbitss_defaults(db):
    """The two defaults point opposite ways — v1 starts both thumbs off, rb2-feedback both on —
    and the bridge merges per top-level key. Mirroring silence would strip the ratings UI from every
    v1 app that simply never mentioned feedback."""
    import rb2

    app = rb2.create_app()
    serve_chat_interface(app, Echo, name="unconfigured")

    extension = app._resolve_extensions()["feedback"]
    extension.configure(app)
    config = extension.config()

    assert config["like"]["enabled"] is True
    assert config["dislike"]["enabled"] is True
    # the sink is still wired: save_feedback hears about a rating however the thumbs got enabled
    ctx = ServerContext(extension_id=extension.id, db=db, runtime=None, background_tasks=set())
    async with extension.lifespan(ctx) as state:
        assert len(state.sinks) == 1


async def test_the_turns_provider_is_recorded_alongside_its_model():
    """`_llm_calls_from_usage` derives a provider per row; without this the conversation-level
    attribution stayed NULL for every mounted ChatInterface."""
    ctx = _ctx()
    await _collect(Reporting, ctx)

    assert ctx.model == "gpt-4o-mini"
    assert ctx.provider is None  # a bare LiteLLM id carries no provider prefix — never a guess


async def test_the_turns_llm_calls_carry_v1s_reported_cost():
    ctx = _ctx()
    await _collect(Reporting, ctx)

    assert [call["reported_cost_usd"] for call in ctx.llm_calls] == [0.001]


class Namespaced(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.core.llms.base import Usage, UsageItem

        yield self.create_text_response("ok")
        yield self.create_usage_response(
            Usage(
                requests=[
                    UsageItem(
                        model="openai/gpt-4o-mini",
                        prompt_tokens=1,
                        completion_tokens=1,
                        total_tokens=2,
                        estimated_cost=0.0,
                    )
                ]
            )
        )


async def test_a_provider_qualified_model_id_fills_the_provider():
    ctx = _ctx()
    await _collect(Namespaced, ctx)

    assert ctx.provider == "openai"
    assert ctx.model == "gpt-4o-mini"


async def test_an_upload_handler_with_an_async_call_still_runs():
    """A callable object whose ``__call__`` is async does not answer to iscoroutinefunction, so the
    sync branch would hand it to to_thread — which merely builds the coroutine and drops it."""
    seen: list[str] = []

    class Handler:
        async def __call__(self, file) -> None:
            seen.append(file.filename)

    class Uploading(ChatInterface):
        def __init__(self) -> None:
            self.upload_handler = Handler()

        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            yield self.create_text_response("ok")

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_upload_run_input())
    await _collect(Uploading, ctx)

    assert seen == ["notes.txt"]


def _upload_run_input() -> RunAgentInput:
    """A run whose trailing user message carries one inline document."""
    return RunAgentInput.model_validate(
        {
            "threadId": "t1",
            "runId": "r1",
            "state": None,
            "messages": [
                {
                    "id": "u1",
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is in this?"},
                        {
                            "type": "document",
                            "source": {"type": "data", "value": "aGVsbG8=", "mimeType": "text/plain"},
                            "metadata": {"name": "notes.txt"},
                        },
                    ],
                }
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )


class Attaching(ChatInterface):
    """Declares an upload handler — v1 derives `supports_upload` from exactly this."""

    async def upload(self, file) -> None:
        return None

    def __init__(self) -> None:
        self.upload_handler = self.upload

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_text_response("ok")


async def test_an_upload_handler_turns_the_composers_attach_button_on():
    """ragbits hides the attach button unless the app opts in, so an interface that declares an
    upload_handler would otherwise lose file upload on v2 without saying so."""
    import rb2

    app = rb2.create_app()
    assert app.uploads_enabled() is False

    serve_chat_interface(app, Attaching, name="attaching")

    assert app.uploads_enabled() is True


class ContextReader(ChatInterface):
    """A v1 app that reads its uploads off ``context.attachments`` — the list v1's own browser put
    there — and renders them itself."""

    def __init__(self) -> None:
        self.upload_handler = self.upload
        self.uploads_seen: list = []
        self.history_seen: list | None = None
        self.context_seen: ChatContext | None = None

    async def upload(self, file) -> None:
        self.uploads_seen.append(file.filename)

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        self.history_seen = list(history)
        self.context_seen = context
        yield self.create_text_response("read it")


_NOTES_TXT = {"filename": "notes.txt", "mime_type": "text/plain", "base64": "aGVsbG8="}


async def test_context_delivery_hands_the_uploads_to_the_interface_off_the_context():
    """The turn is fed no synthesized history message: the app reads the file where v1 put it and
    decides itself how the model sees it. Afterwards the file is retained in memory as a provider-
    native ``file`` part, before the turn's text, so a later turn still sees it once."""
    prior = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "yes"}]
    interface = ContextReader()
    ctx = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_upload_run_input(), memory=json.dumps(prior).encode()
    )

    events = [e async for e in RagbitsChatAdapter(interface=interface, attachments_in_context=True).stream(ctx)]

    assert events[-1].type == EventType.RUN_FINISHED
    assert interface.context_seen.attachments == [_NOTES_TXT]
    assert interface.history_seen == prior
    assert interface.uploads_seen == ["notes.txt"]  # the handler gate is unchanged
    assert json.loads(memory_full(ctx)) == [
        *prior,
        {"role": "user", "content": [{"type": "file", "file": {"file_data": "data:text/plain;base64,aGVsbG8="}}]},
        {"role": "user", "content": "what is in this?"},
        {"role": "assistant", "content": "read it"},
    ]


async def test_history_delivery_stays_the_default():
    interface = ContextReader()
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_upload_run_input())

    async for _ in RagbitsChatAdapter(interface=interface).stream(ctx):
        pass

    assert interface.history_seen[-1]["content"][0]["type"] == "image_url"
    assert getattr(interface.context_seen, "attachments", None) is None


async def test_context_delivery_refuses_a_linked_attachment_before_chat():
    """A ``url`` source has no bytes for the handler and v1 never took a link for a file — so it is
    refused, not forwarded around the app's validation."""
    interface = ContextReader()
    run_input = RunAgentInput.model_validate(
        {
            "threadId": "t1",
            "runId": "r1",
            "state": None,
            "messages": [
                {
                    "id": "u1",
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "and this one?"},
                        {
                            "type": "image",
                            "source": {"type": "url", "value": "https://example.test/a.png", "mimeType": "image/png"},
                        },
                    ],
                }
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input)

    with pytest.raises(ValueError, match="Upload the file itself"):
        async for _ in RagbitsChatAdapter(interface=interface, attachments_in_context=True).stream(ctx):
            pass

    assert interface.context_seen is None
    assert ctx.memory is None


@pytest.mark.parametrize("in_context", [False, True])
@pytest.mark.parametrize("with_handler", [True, False])
async def test_an_undecodable_attachment_refuses_the_turn_before_chat(in_context, with_handler):
    """The adapter's backstop behind the request gate: a data source that is not base64 stops the
    turn under either delivery, whether or not the interface declared an upload handler — the raw
    text must never be forwarded to the model as if it were a file."""
    interface = ContextReader()
    if not with_handler:
        interface.upload_handler = None
    run_input = _upload_run_input()
    run_input.messages[0].content[1].source.value = "%%not-base64%%"
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input)

    # Off the context the adapter's own decode refuses; on it the gate's verdict, re-applied by
    # `context_attachments` before the handler runs, names the same fault first.
    with pytest.raises(ValueError, match="could not be decoded|not valid base64"):
        async for _ in RagbitsChatAdapter(interface=interface, attachments_in_context=in_context).stream(ctx):
            pass

    assert interface.context_seen is None
    assert interface.uploads_seen == []
    assert ctx.memory is None


async def test_context_delivery_refuses_a_mixed_message_before_any_handler_side_effect():
    """One good file and one link in the same message: the link refuses the turn before the
    upload handler is offered the good file, so a refused turn leaves no handler side effect."""
    interface = ContextReader()
    run_input = RunAgentInput.model_validate(
        {
            "threadId": "t1",
            "runId": "r1",
            "state": None,
            "messages": [
                {
                    "id": "u1",
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "these two"},
                        {
                            "type": "document",
                            "source": {"type": "data", "value": "aGVsbG8=", "mimeType": "text/plain"},
                            "metadata": {"name": "notes.txt"},
                        },
                        {
                            "type": "image",
                            "source": {"type": "url", "value": "https://example.test/a.png", "mimeType": "image/png"},
                        },
                    ],
                }
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input)

    with pytest.raises(ValueError, match="Upload the file itself"):
        async for _ in RagbitsChatAdapter(interface=interface, attachments_in_context=True).stream(ctx):
            pass

    assert interface.uploads_seen == []
    assert interface.context_seen is None


async def test_serve_chat_interface_names_the_delivery_at_mount():
    import rb2

    adapter = serve_chat_interface(rb2.create_app(), ContextReader, name="reader", attachments_in_context=True)

    assert adapter.attachments_in_context is True
    assert serve_chat_interface(rb2.create_app(), Attaching, name="attaching").attachments_in_context is False


class SyncUploader(ChatInterface):
    """A handler v1 accepts (`Callable[[UploadFile], Any]`) but cannot be cancelled here."""

    def upload(self, file) -> None:
        return None

    def __init__(self) -> None:
        self.upload_handler = self.upload

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_text_response("ok")


async def test_a_sync_upload_handler_is_named_at_boot_as_uncancellable(caplog):
    """`asyncio.to_thread` abandons the await, not the thread: a stopped run leaves a sync handler
    running and its side effects still land. There is no cancellable boundary for arbitrary sync
    Python, so the honest move is to say so once — not to refuse an app v1 itself accepts."""
    import rb2

    with caplog.at_level(logging.WARNING, logger="rb2.adapters.ragbits.chat_interface"):
        serve_chat_interface(rb2.create_app(), SyncUploader, name="sync-upload")

    assert "CANNOT be cancelled" in caplog.text
    assert "SyncUploader" in caplog.text


async def test_an_async_upload_handler_is_not_warned_about(caplog):
    """The documented shape — cancellation works, so there is nothing to say."""
    import rb2

    with caplog.at_level(logging.WARNING, logger="rb2.adapters.ragbits.chat_interface"):
        serve_chat_interface(rb2.create_app(), Attaching, name="async-upload")

    assert "CANNOT be cancelled" not in caplog.text


async def test_an_interface_without_uploads_leaves_the_button_off():
    import rb2

    app = rb2.create_app()
    serve_chat_interface(app, Echo, name="plain")

    assert app.uploads_enabled() is False


class Thinking(ChatInterface):
    """Streams a model's private reasoning the way a v1 app has to: its own content type."""

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.chat.interface.types import ChatResponse, ResponseContent

        class ReasoningContent(ResponseContent):
            delta: str

            def get_type(self) -> str:
                return "reasoning"

        class ReasoningResponse(ChatResponse[ReasoningContent]):
            pass

        yield ReasoningResponse(content=ReasoningContent(delta="weighing "))
        yield ReasoningResponse(content=ReasoningContent(delta="the options"))
        yield self.create_text_response("Here is the answer.")


async def test_a_v1_reasoning_response_becomes_native_reasoning_events():
    """v1's union has no reasoning type, but ragbits has first-class events and a panel for it —
    so this must not fall through to the generic 'unstyled JSON card' path."""
    events = await _collect(Thinking, _ctx())

    assert [e.type for e in events] == [
        EventType.RUN_STARTED,
        EventType.REASONING_START,
        EventType.REASONING_MESSAGE_START,
        EventType.REASONING_MESSAGE_CONTENT,
        EventType.REASONING_MESSAGE_CONTENT,
        # the answer closes the thinking panel before opening its own message
        EventType.REASONING_MESSAGE_END,
        EventType.REASONING_END,
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_END,
        EventType.RUN_FINISHED,
    ]
    deltas = [e.delta for e in events if e.type == EventType.REASONING_MESSAGE_CONTENT]
    assert "".join(deltas) == "weighing the options"


async def test_reasoning_is_not_stored_as_the_assistants_reply():
    """The panel is the model's private thinking — it must not become the memory the next turn
    is answered from."""
    ctx = _ctx()
    await _collect(Thinking, ctx)

    assert json.loads(memory_full(ctx))[-1] == {"role": "assistant", "content": "Here is the answer."}


class OddReasoning(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from ragbits.chat.interface.types import ChatResponse, ResponseContent

        class Weird(ResponseContent):
            summary: str

            def get_type(self) -> str:
                return "reasoning"

        class WeirdResponse(ChatResponse[Weird]):
            pass

        yield WeirdResponse(content=Weird(summary="not a delta"))


async def test_a_reasoning_type_without_a_delta_still_falls_back_to_a_visible_card():
    """Better an unstyled card than text quietly routed into the wrong panel."""
    events = await _collect(OddReasoning, _ctx())

    assert _custom(events, "ragbits.reasoning") == {"summary": "not a delta"}
    assert not [e for e in events if e.type == EventType.REASONING_START]


class ToolUsing(ChatInterface):
    """An interface that builds its own agent — so the adapter cannot hand it tools directly."""

    seen: list = []

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        from rb2.adapters.ragbits import connected_tools

        ToolUsing.seen = connected_tools()
        yield self.create_text_response("ok")


def test_connection_tools_reach_an_interface_that_builds_its_own_agent(db_conn, tenant, monkeypatch):
    """A mounted ChatInterface owns its agent end to end, so there is no argument the adapter could
    pass unlocked tools through — they ride a ContextVar, the seam `run_context()` already uses for
    approvals. Driven over HTTP because the catalog only gets its database from the app lifespan."""
    import rb2
    from fastapi.testclient import TestClient
    from rb2.connections import StaticApiKeyResolver, connections

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("_TEST_CONN_KEY", "secret")

    class Notes:
        def __init__(self, access_token: str) -> None:
            self.token = access_token

        async def search_notes(self, query: str) -> str:
            """Search the notes.

            Args:
                query: what to look for
            """
            return "found"

    conns = connections()
    conns.add("notes", display_name="Notes", resolver=StaticApiKeyResolver(env_var="_TEST_CONN_KEY"))
    conns.tools("notes")(Notes)

    app = rb2.create_app()
    app.use(conns)
    serve_chat_interface(app, ToolUsing, name="tooling")
    ToolUsing.seen = []

    with TestClient(app.fastapi(db=db_conn)) as client:
        response = client.post(
            "/agui",
            json={
                "threadId": "conn-1",
                "runId": "r1",
                "messages": [{"id": "u1", "role": "user", "content": "hi"}],
                "tools": [],
                "context": [],
                "state": None,
                "forwardedProps": {"agent": "tooling"},
            },
        )
    assert response.status_code == 200
    assert [t.name for t in ToolUsing.seen] == ["notes__search_notes"]


async def test_no_catalog_means_no_tools_and_no_crash():
    ToolUsing.seen = ["stale"]
    await _collect(ToolUsing, _ctx())

    assert ToolUsing.seen == []


async def test_a_v1_user_settings_form_is_mirrored_onto_ragbits_settings():
    """v1 declares the form; ragbits owns the panel, the storage and the per-turn delivery. Only the
    declaration crosses — which is what makes an unmodified v1 app get its settings UI back."""
    import rb2
    import rb2.settings
    from pydantic import BaseModel
    from ragbits.chat.interface.forms import UserSettings

    class Prefs(BaseModel):
        extended_reasoning: bool = False

    class Configurable(Echo):
        user_settings = UserSettings(form=Prefs)

    app = rb2.create_app()
    serve_chat_interface(app, Configurable, name="configurable")

    extension = app._resolve_extensions()["settings"]
    extension.configure(app)

    assert set(extension.config()["form"]["properties"]) == {"extended_reasoning"}
    assert rb2.settings.EXTENSION_ID == "settings"


async def test_an_interface_without_a_settings_form_declares_nothing():
    """`UserSettings()` with no form is silence, not an instruction to turn the feature on — the
    same rule the feedback bridge needed."""
    import rb2

    app = rb2.create_app()
    serve_chat_interface(app, Echo, name="plain-settings")

    extension = app._resolve_extensions()["settings"]
    extension.configure(app)

    assert extension.config() == {"enabled": False}
    assert not app.inspect_features().explain("settings").available_by_default


# --- chunked content: the one place the chat path accumulates ---------------------------------
#
# A v1 app streams a generated file in pieces and every piece is held until the last one lands, so
# an app that streams something enormous — or starts files it never finishes — grows the worker's
# memory with nothing standing in the way. These are also the first tests this feature has had.


def _chunk(chunk_id: str, index: int, total: int, data: str, *, mime: str = "text/plain"):
    return ChunkedContentResponse(
        content=ChunkedContent(
            id=chunk_id,
            content_type="file",
            chunk_index=index,
            total_chunks=total,
            mime_type=mime,
            data=data,
        )
    )


def _feed(mapper: ChatResponseMapper, *responses) -> None:
    for response in responses:
        list(mapper.map(response))


def _mapper_with_sink():
    """A mapper plus the artifact sink `emit_artifact` writes into, as the adapter wires it."""
    mapper = ChatResponseMapper("m1")
    sink = ArtifactSink()
    return mapper, sink, set_artifact_sink(sink)


def _b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode()


def test_a_chunked_file_reassembles_and_reaches_the_artifact_sink():
    """The happy path, previously untested: two pieces become one artifact."""
    mapper, sink, token = _mapper_with_sink()
    try:
        # base64 is decoded only once the pieces are joined, so split the ENCODED form
        encoded = _b64(b"hello world, this is a generated report")
        _feed(mapper, _chunk("f1", 0, 2, encoded[:8]), _chunk("f1", 1, 2, encoded[8:]))
    finally:
        reset_artifact_sink(token)

    assert [(a.name, a.data, a.mime_type) for a in sink.items] == [
        ("f1", b"hello world, this is a generated report", "text/plain")
    ]
    assert mapper.unfinished_chunks() == []


def test_an_undecodable_chunked_file_is_dropped():
    mapper, sink, token = _mapper_with_sink()
    try:
        _feed(mapper, _chunk("f1", 0, 1, "!!!not base64!!!"))
    finally:
        reset_artifact_sink(token)

    assert sink.items == []


def test_a_chunked_file_over_the_size_cap_is_dropped_and_stays_dropped():
    mapper, sink, token = _mapper_with_sink()
    oversized = "A" * ((MAX_CHUNKED_BYTES // 3 * 4) + 8)  # base64 for just over the cap
    try:
        _feed(mapper, _chunk("big", 0, 2, oversized))
        # the final chunk must not resurrect it
        _feed(mapper, _chunk("big", 1, 2, _b64(b"tail")))
    finally:
        reset_artifact_sink(token)

    assert sink.items == []
    # refused, not "started and never completed" — those are different failures
    assert mapper.unfinished_chunks() == []


def test_only_so_many_chunked_files_may_stream_at_once():
    mapper, sink, token = _mapper_with_sink()
    try:
        for i in range(MAX_CONCURRENT_CHUNKED):
            _feed(mapper, _chunk(f"f{i}", 0, 2, _b64(b"x")))
        _feed(mapper, _chunk("one-too-many", 0, 2, _b64(b"x")))
    finally:
        reset_artifact_sink(token)

    buffering = mapper.unfinished_chunks()
    assert len(buffering) == MAX_CONCURRENT_CHUNKED
    assert "one-too-many" not in buffering


def test_the_first_chunk_decides_the_stream_shape():
    """A later chunk claiming a *lower* total would assemble the file early — from the pieces that
    happen to have arrived — and emit it truncated, which is worse than dropping it: the user gets a
    corrupt file that looks fine. The first chunk's count is the stream's shape."""
    mapper, sink, token = _mapper_with_sink()
    encoded = _b64(b"three pieces make one whole file")
    third = len(encoded) // 3
    try:
        _feed(mapper, _chunk("f1", 0, 3, encoded[:third]))
        _feed(mapper, _chunk("f1", 1, 2, encoded[third : third * 2]))  # claims 2 — must not assemble
        assert sink.items == [], "assembled early: the artifact would be truncated"
        _feed(mapper, _chunk("f1", 2, 3, encoded[third * 2 :]))
    finally:
        reset_artifact_sink(token)

    assert [a.data for a in sink.items] == [b"three pieces make one whole file"]


def test_a_duplicate_chunk_index_is_ignored():
    mapper, sink, token = _mapper_with_sink()
    encoded = _b64(b"abcdefgh")
    try:
        _feed(mapper, _chunk("f1", 0, 2, encoded[:4]))
        _feed(mapper, _chunk("f1", 0, 2, "ZZZZ"))  # same index again — must not overwrite
        _feed(mapper, _chunk("f1", 1, 2, encoded[4:]))
    finally:
        reset_artifact_sink(token)

    assert [a.data for a in sink.items] == [b"abcdefgh"]


def test_a_flood_of_tiny_chunks_cannot_grow_the_buffer_without_bound():
    """The byte cap alone was not a memory bound.

    The size was estimated as `len(data) * 3 // 4`, which floors to **zero** for anything under four
    characters — so an app streaming one-character chunks accumulated a dict entry each while the
    total it was checked against never moved off zero. Counting the encoded length instead makes
    every chunk cost something, and the piece cap bounds the entries independently.
    """
    mapper, sink, token = _mapper_with_sink()
    try:
        for index in range(MAX_CHUNKS_PER_FILE + 50):
            _feed(mapper, _chunk("flood", index, MAX_CHUNKS_PER_FILE + 50, "A"))
    finally:
        reset_artifact_sink(token)

    assert sink.items == []
    assert mapper.unfinished_chunks() == []  # refused outright, never buffered


def test_a_file_declaring_more_pieces_than_allowed_is_refused():
    """Every piece costs a dict entry whatever it weighs, so the piece count needs its own cap."""
    mapper, sink, token = _mapper_with_sink()
    try:
        _feed(mapper, _chunk("many", 0, MAX_CHUNKS_PER_FILE + 1, _b64(b"x")))
    finally:
        reset_artifact_sink(token)

    assert sink.items == []
    assert mapper.unfinished_chunks() == []


@pytest.mark.parametrize("index", [-1, 2, 99])
def test_a_chunk_index_outside_the_declared_range_is_ignored(index):
    """It can never complete the file — `len(parts)` would pass `total` with slots still empty — so
    it exists only to occupy an entry. The stream itself is kept: one stray chunk from a buggy app
    should not discard a file that is otherwise arriving correctly."""
    mapper, sink, token = _mapper_with_sink()
    encoded = _b64(b"hello world")
    try:
        _feed(mapper, _chunk("f1", 0, 2, encoded[:8]))
        _feed(mapper, _chunk("f1", index, 2, "ZZZZ"))  # out of range — ignored, not fatal
        _feed(mapper, _chunk("f1", 1, 2, encoded[8:]))
    finally:
        reset_artifact_sink(token)

    assert [item.data for item in sink.items] == [b"hello world"]  # the good stream still assembles
    assert mapper.unfinished_chunks() == []


def test_a_nonsense_chunk_count_is_refused():
    """`total_chunks=0` made `len(parts) < total` false immediately, assembling from one chunk."""
    mapper, sink, token = _mapper_with_sink()
    try:
        _feed(mapper, _chunk("f1", 0, 0, _b64(b"partial")))
    finally:
        reset_artifact_sink(token)

    assert sink.items == []
    assert mapper.unfinished_chunks() == []


def test_an_abandoned_chunked_file_is_still_reported():
    """The app stopped sending — distinct from the adapter refusing, and still worth a log line."""
    mapper, sink, token = _mapper_with_sink()
    try:
        _feed(mapper, _chunk("f1", 0, 3, _b64(b"start")))
    finally:
        reset_artifact_sink(token)

    assert mapper.unfinished_chunks() == ["f1"]


class ChunkedFile(ChatInterface):
    """An interface that streams a small file, the way a v1 app emits a generated export."""

    async def chat(self, message: str, history=None, context=None) -> AsyncGenerator:
        encoded = base64.b64encode(b"report bytes").decode()
        yield _chunk("export.txt", 0, 2, encoded[:6])
        yield _chunk("export.txt", 1, 2, encoded[6:])
        yield self.create_text_response("here is your export")


async def test_a_streamed_file_survives_the_whole_adapter_path():
    """End to end through the adapter, not just the mapper: the artifact reaches the turn."""
    events = await _collect(ChunkedFile, _ctx())

    artifact = next(e for e in events if e.type == EventType.CUSTOM and e.name == ARTIFACT_EVENT)
    assert artifact.value["name"] == "export.txt"
    assert artifact.value["mimeType"] == "text/plain"
    # the reply still streams alongside it
    assert any(e.type == EventType.TEXT_MESSAGE_CONTENT for e in events)


def test_the_refused_set_does_not_become_the_leak_it_guards_against():
    """`_refused` is only an optimisation — a set that grows once per refused id (plus a warning
    each) is the same unbounded accumulation the chunk cap exists to prevent."""
    mapper, sink, token = _mapper_with_sink()
    try:
        for i in range(MAX_REFUSED_TRACKED * 3):
            _feed(mapper, _chunk(f"junk-{i}", 0, 0, _b64(b"x")))  # total_chunks=0 → refused
    finally:
        reset_artifact_sink(token)

    assert len(mapper._refused) == MAX_REFUSED_TRACKED
    assert mapper._chunks == {}  # nothing was ever buffered
    assert sink.items == []


def test_a_late_chunk_with_a_bogus_total_frees_the_buffer_it_refuses():
    """Refusal must release the pending pieces, wherever it happens. A *later* chunk carrying a
    bogus ``total_chunks`` refused the file after it had started accumulating; the orphaned buffer
    then occupied a concurrency slot for the rest of the turn and was misreported by
    ``unfinished_chunks()`` as a file the app never completed — a different failure than the one
    that actually happened, sending whoever reads the log looking in the wrong place."""
    mapper, sink, token = _mapper_with_sink()
    try:
        _feed(mapper, _chunk("f1", 0, 3, _b64(b"begun")))
        assert mapper.unfinished_chunks() == ["f1"]
        _feed(mapper, _chunk("f1", 1, 0, _b64(b"bogus")))  # total_chunks=0 on a later chunk

        # refused, not "never completed" — and the buffer is gone, so the slot is free again
        assert mapper.unfinished_chunks() == []
        for i in range(MAX_CONCURRENT_CHUNKED):
            _feed(mapper, _chunk(f"after-{i}", 0, 2, _b64(b"x")))
        assert len(mapper.unfinished_chunks()) == MAX_CONCURRENT_CHUNKED
    finally:
        reset_artifact_sink(token)

    assert sink.items == []


@pytest.mark.parametrize("mode", ["async", "sync", "async-call"])
async def test_a_raising_upload_handler_stops_before_chat(mode, caplog):
    seen = []
    chats = []

    def reject(file):
        seen.append(file)
        raise RuntimeError("private validation service credential")

    async def reject_async(file):
        reject(file)

    class Handler:
        async def __call__(self, file):
            reject(file)

    class Failing(ChatInterface):
        def __init__(self) -> None:
            self.upload_handler = {"sync": reject, "async": reject_async, "async-call": Handler()}[mode]

        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            chats.append(message)
            yield self.create_text_response("must not run")

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_upload_run_input())
    with caplog.at_level("WARNING"), pytest.raises(ValueError, match="attachment could not be accepted") as caught:
        await _collect(Failing, ctx)
    assert "credential" not in str(caught.value)
    assert chats == []
    assert len(seen) == 1
    assert ctx.memory is None
    assert "upload_handler refused" in caplog.text
