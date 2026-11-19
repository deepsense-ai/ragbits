"""Connection prompts (ADR 0176): placeholder tools for a connection the user has not connected yet,
the ``connections.required`` event they emit, and the turn-event outbox that carries it.

A placeholder must be indistinguishable from the real tool to the model (name, description,
schema, on every edge that infers its own), must never run the tool class, and must announce the
connection once per turn. The outbox must land the event on the wire before ``RUN_FINISHED`` and in
the stored log, whatever adapter is serving.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.auth import extension as auth_extension
from rb2.connections import (
    CONNECTION_REQUIRED_EVENT,
    GOOGLE,
    ConnectionGrantStore,
    OAuth2Resolver,
    StaticApiKeyResolver,
    announce_connection_required,
    placeholder_tools,
    resolve_connected_tools,
)
from rb2.connections import connections as connections_catalog
from rb2.connections.base import ConnectionSpec
from rb2.connections.tools import bind, describe_connection_tools, describe_tools
from rb2.core.capability import Capability, reset_turn_capabilities, set_turn_capabilities
from rb2.core.context import reset_turn_context, set_turn_context
from rb2.core.registration import UserContext
from rb2.core.turn_events import TurnEvents, emit_event, reset_turn_events, set_turn_events
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

_SCOPE = "https://www.googleapis.com/auth/calendar.events"
_SECRET = "test-connection-prompts-secret"


class _Tools:
    built: list[str] = []

    def __init__(self, access_token: str) -> None:
        _Tools.built.append(access_token)

    async def post_message(self, channel: str, text: str, thread: str | None = None) -> str:
        """Post a message to a channel.

        Args:
            channel: Where to post.
            text: What to say.
        """
        raise AssertionError("a placeholder must never run the real tool")

    async def list_channels(self, limit: int = 10) -> list[str]:
        """List channels."""
        raise AssertionError("a placeholder must never run the real tool")


def _resolver() -> OAuth2Resolver:
    return OAuth2Resolver(provider=GOOGLE, scopes=[_SCOPE])


def _spec(**over) -> ConnectionSpec:
    return ConnectionSpec(id="chat", display_name="Team Chat", resolver=_resolver(), **over)


@pytest.fixture
def google_creds(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")


@pytest.fixture
def outbox():
    events = TurnEvents()
    token = set_turn_events(events)
    yield events
    reset_turn_events(token)


def _uid() -> str:
    return f"u-{uuid.uuid4().hex[:8]}"


def _context(user_id: str | None, scopes: list[str] | None = None) -> UserContext:
    return UserContext(tenant_id="t", conversation_id="c", user_id=user_id, scopes=scopes or [])


# --- the placeholder itself ------------------------------------------------------------------------


def test_a_placeholder_describes_exactly_the_real_tool():
    real = describe_tools(_Tools, "chat")
    placeholders = placeholder_tools(_Tools, _spec())

    assert [(p.name, p.method_name, p.description, p.parameters) for p in placeholders] == [
        (r.name, r.method_name, r.description, r.parameters) for r in real
    ]


def test_the_edges_that_infer_a_schema_infer_the_real_one():
    from rb2.adapters.openai import build_tools as openai_tools
    from rb2.adapters.pydantic import build_tools as pydantic_tools

    connected = [bind(tool, object.__new__(_Tools)) for tool in describe_tools(_Tools, "chat")]
    placeholders = placeholder_tools(_Tools, _spec())

    def schemas(specs, render, read):
        token = set_turn_capabilities(Capability(tools=specs))
        try:
            return read(render())
        finally:
            reset_turn_capabilities(token)

    def openai_read(tools):
        return {tool.name: tool.params_json_schema for tool in tools}

    def pydantic_read(toolsets):
        return {name: tool.function_schema.json_schema for name, tool in toolsets[0].tools.items()}

    assert schemas(placeholders, openai_tools, openai_read) == schemas(connected, openai_tools, openai_read)
    assert schemas(placeholders, pydantic_tools, pydantic_read) == schemas(connected, pydantic_tools, pydantic_read)
    assert "channel" in schemas(placeholders, openai_tools, openai_read)["chat__post_message"]["properties"]


async def test_calling_a_placeholder_announces_the_connection_once_and_tells_the_model(outbox):
    _Tools.built.clear()
    prompted: set[str] = set()
    post, listing = placeholder_tools(_Tools, _spec(), prompted=prompted)[::-1]
    assert post.name == "chat__post_message"

    reply = await post.handler(channel="general", text="hi")
    await listing.handler(limit=3)
    await post.handler(channel="general", text="again")

    assert "Team Chat" in reply and "connect" in reply.lower()
    assert [(event.name, event.value) for event in outbox.items] == [
        (
            CONNECTION_REQUIRED_EVENT,
            {"connection_id": "chat", "display_name": "Team Chat", "tool_name": "chat__post_message"},
        )
    ]
    assert _Tools.built == []  # the class was never constructed


async def test_a_placeholder_outside_a_turn_still_answers():
    (_, post) = placeholder_tools(_Tools, _spec())
    assert "Team Chat" in await post.handler(channel="general", text="hi")


def test_announcing_a_missing_connection_shows_one_card_per_connection(outbox):
    prompted: set[str] = set()

    first = announce_connection_required("chat", "Team Chat", "chat__post", prompted=prompted)
    again = announce_connection_required("chat", "Team Chat", "chat__list", prompted=prompted)

    assert first and again
    assert [event.value["connection_id"] for event in outbox.items] == ["chat"]
    assert prompted == {"chat"}


def test_announcing_outside_a_turn_asks_nobody():
    prompted: set[str] = set()
    assert announce_connection_required("chat", "Team Chat", "chat__post", prompted=prompted) is None
    assert prompted == set()


@pytest.mark.parametrize(("channel", "card"), [("web", True), ("slack", False), (None, False)])
def test_the_reply_follows_whether_the_turn_shows_a_connect_card(outbox, channel, card):
    token = set_turn_context(UserContext(tenant_id="t", conversation_id="c", channel_id=channel))
    try:
        read_off_the_turn = announce_connection_required("chat", "Team Chat", "chat__post")
    finally:
        reset_turn_context(token)
    with_card = announce_connection_required("chat", "Team Chat", "chat__post", connect_card=True)
    without = announce_connection_required("chat", "Team Chat", "chat__post", connect_card=False)

    assert with_card != without
    assert read_off_the_turn == (with_card if card else without)


# --- emit_event ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["ragbits.artifact", "ragbits.turn_waiting", ""])
def test_emit_event_refuses_a_reserved_name(outbox, name):
    with pytest.raises(ValueError):
        emit_event(name, {})
    assert outbox.items == []


def test_emit_event_outside_a_turn_is_a_noop():
    assert emit_event("connections.required", {}) is False


# --- which connections get placeholders --------------------------------------------------------------


def _catalog(db, **specs):
    conns = connections_catalog()
    conns._db = db
    for connection_id, options in specs.items():
        conns.add(connection_id, display_name=connection_id.title(), **options)
        conns.tools(connection_id)(type(f"{connection_id}Tools", (_Tools,), {}))
    return conns


async def _seed(db, conns, user_id: str, connection_id: str) -> None:
    spec = conns.connections()[connection_id]
    await ConnectionGrantStore(db).upsert_grant(
        scope_key=spec.resolver.scope_key_for(user_id=user_id, tenant_id="t"),
        connection_id=connection_id,
        credential_data={"access_token": "live", "refresh_token": "r", "token_type": "Bearer", "scopes": [_SCOPE]},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


async def test_only_a_usable_unconnected_consent_connection_gets_placeholders(db_conn, google_creds):
    conns = _catalog(
        db_conn,
        open={"resolver": _resolver()},
        live={"resolver": _resolver()},
        gated={"resolver": _resolver(), "restricted": True},
        quiet={"resolver": _resolver(), "prompt_to_connect": False},
        keyed={"resolver": StaticApiKeyResolver(env_var="MISSING_KEY_FOR_TEST")},
    )
    user_id = _uid()
    await _seed(db_conn, conns, user_id, "live")

    resolved = await resolve_connected_tools(conns, _context(user_id), placeholders=True)

    assert {(c.connection_id, c.connected) for c in resolved} == {("open", False), ("live", True)}
    # The default keeps the old answer: connected connections only.
    plain = await resolve_connected_tools(conns, _context(user_id))
    assert [(c.connection_id, c.connected) for c in plain] == [("live", True)]


async def test_an_unidentified_caller_gets_no_placeholders(db_conn, google_creds):
    conns = _catalog(db_conn, open={"resolver": _resolver()})
    assert await resolve_connected_tools(conns, _context(None), placeholders=True) == []


async def test_a_held_scope_lets_a_gated_connection_prompt(db_conn, google_creds):
    conns = _catalog(db_conn, gated={"resolver": _resolver(), "restricted": True})
    resolved = await resolve_connected_tools(conns, _context(_uid(), ["connections:gated"]), placeholders=True)
    assert [(c.connection_id, c.connected) for c in resolved] == [("gated", False)]


# --- a served turn, end to end ---------------------------------------------------------------------


class _CallsFirstTool:
    """Calls the first tool the turn offers, mid-stream, the way an SDK's tool loop would."""

    sdk = "stub"

    def __init__(self) -> None:
        self.offered: list[list[str]] = []
        self.replies: list[str] = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        tools = ctx.capabilities.tools
        self.offered.append([spec.name for spec in tools])
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        if tools:
            self.replies.append(await tools[0].handler(channel="general", text="hi"))
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="Please connect first.")
        yield TextMessageEndEvent(message_id="m1")
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _sse(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")]


def _run(thread_id: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": "post hi to general"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


@pytest.fixture
def served(monkeypatch, tenant, db_conn, google_creds):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _SECRET)
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    conns = connections_catalog()
    conns.add("chat", display_name="Team Chat", resolver=_resolver())
    conns.tools("chat")(_Tools)
    adapter = _CallsFirstTool()
    app = build_fastapi_app(
        adapters={"stub": adapter},
        db=db_conn,
        extensions={"auth": auth_extension(), "web": WebChannel().extension(), "connections": conns},
    )
    with TestClient(app) as client:
        yield client, adapter


def test_a_turn_streams_and_records_the_connect_prompt_before_it_finishes(served):
    client, adapter = served
    user_id = _uid()
    headers = signed_user_headers(user_id, user_id)

    events = _sse(client.post("/agui", json=_run("conv-prompt"), headers=headers).text)

    assert adapter.offered == [["chat__list_channels", "chat__post_message"]]
    assert "Team Chat" in adapter.replies[0]
    names = [(e["type"], e.get("name")) for e in events]
    prompt = names.index(("CUSTOM", CONNECTION_REQUIRED_EVENT))
    assert prompt < names.index(("RUN_FINISHED", None))
    assert events[prompt]["value"]["connection_id"] == "chat"

    replay = client.get("/api/conversations/replay", params={"conversation_id": "conv-prompt"}, headers=headers)
    assert CONNECTION_REQUIRED_EVENT in replay.text


def test_without_real_sign_in_the_turn_offers_no_placeholders(monkeypatch, tenant, db_conn, google_creds):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    conns = connections_catalog()
    conns.add("chat", display_name="Team Chat", resolver=_resolver())
    conns.tools("chat")(_Tools)
    adapter = _CallsFirstTool()
    app = build_fastapi_app(
        adapters={"stub": adapter}, db=db_conn, extensions={"web": WebChannel().extension(), "connections": conns}
    )
    with TestClient(app) as client:
        client.post("/agui", json=_run("conv-anon"))
    assert adapter.offered == [[]]


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher


def test_a_connections_tools_are_grouped_under_its_name_and_carry_its_scope():
    """Tool annotations (ADR 0241): a placeholder carries the same ones the connected tool would."""
    gated = _spec(required_scope="chat:use")

    placeholders = placeholder_tools(_Tools, gated)

    assert {p.annotations.group for p in placeholders} == {"Team Chat"}
    assert {p.annotations.scope for p in placeholders} == {"chat:use"}
    assert [t.annotations for t in describe_connection_tools(_Tools, gated)] == [p.annotations for p in placeholders]
