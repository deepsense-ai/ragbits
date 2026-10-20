"""The Slack channel's webhook half: Slack's signature is the credential on this route, the
``url_verification`` handshake is answered, one message is handled once however many times Slack
delivers it, another workspace is silence, and everything is acknowledged before anything runs.
Handling itself is the handler module's and is proven separately; here a recorder stands in."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.slack import SCHEMA, InboundMessage, slack
from rb2.slack.store import ThreadStore

SECRET = "test-signing-secret"
TEAM = "T-webhook"


class FakeSlackClient:
    def __init__(self) -> None:
        self.posts: list[dict] = []

    async def bot_user_id(self) -> str:
        return "UBOT"

    async def post_message(self, *, channel, thread_ts, text) -> None:
        self.posts.append({"channel": channel, "thread_ts": thread_ts, "text": text})

    async def start_stream(self, *, channel, thread_ts, recipient_team_id, recipient_user_id, text) -> str:
        return "9.000"

    async def append_stream(self, *, channel, ts, text) -> None: ...

    async def stop_stream(self, *, channel, ts, text) -> None: ...

    async def set_status(self, *, channel, thread_ts, status) -> None: ...


class Recorder:
    """A handler that records what it was handed and lets the (sync) test wait for it."""

    def __init__(self) -> None:
        self.messages: list[InboundMessage] = []
        self.handed: list[tuple[type, type, str]] = []  # what the channel passed, asserted by the test
        self.handled = threading.Event()

    async def __call__(self, runtime, store, client, settings, msg) -> None:
        # No assertions here: the channel's `_handle` swallows a handler's exception by design, so
        # an assert in this coroutine could never fail a test. Record, and let the test look.
        self.handed.append((type(store), type(client), settings.team_id))
        self.messages.append(msg)
        self.handled.set()


@pytest.fixture
def channel_app(db_conn, monkeypatch):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    recorder = Recorder()
    fake = FakeSlackClient()
    app = build_fastapi_app(
        adapters={},
        extensions={
            "slack": slack(
                signing_secret=SECRET,
                bot_token="xoxb-test",
                team_id=TEAM,
                client_factory=lambda token: fake,
                handler=recorder,
            ),
        },
        db=db_conn,
    )
    with TestClient(app) as client:
        yield client, recorder


def _signed(body: dict | bytes, *, secret: str = SECRET, timestamp: str | None = None) -> tuple[bytes, dict[str, str]]:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    ts = timestamp or str(int(time.time()))
    signature = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    return raw, {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": signature, "Content-Type": "application/json"}


def _event(*, team: str = TEAM, ts: str, channel: str = "D1", user: str = "U1", text: str = "hello") -> dict:
    return {
        "type": "event_callback",
        "team_id": team,
        "event_id": f"Ev-{ts}",
        "event": {"type": "message", "channel": channel, "channel_type": "im", "user": user, "ts": ts, "text": text},
    }


def test_a_request_slack_did_not_sign_is_refused_before_anything_is_read(channel_app):
    client, recorder = channel_app
    body, headers = _signed(_event(ts="1.0"), secret="not-the-secret")
    assert client.post("/slack/events", content=body, headers=headers).status_code == 401
    body, headers = _signed(_event(ts="1.0"))
    headers.pop("X-Slack-Signature")
    assert client.post("/slack/events", content=body, headers=headers).status_code == 401
    # A timestamp that is not a number is an unsigned request too — never a 500 from slack_sdk's int().
    body, headers = _signed(_event(ts="1.0"))
    headers["X-Slack-Request-Timestamp"] = "not-a-number"
    assert client.post("/slack/events", content=body, headers=headers).status_code == 401
    assert recorder.messages == []


def test_the_url_verification_handshake_echoes_the_challenge(channel_app):
    client, _ = channel_app
    body, headers = _signed({"type": "url_verification", "challenge": "abc123", "token": "ignored"})
    response = client.post("/slack/events", content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"challenge": "abc123"}


def test_a_message_is_acknowledged_at_once_and_handled_exactly_once(channel_app):
    client, recorder = channel_app
    ts = f"{time.time():.6f}"
    body, headers = _signed(_event(ts=ts))

    first = client.post("/slack/events", content=body, headers=headers)
    assert first.status_code == 200
    assert first.headers["x-slack-no-retry"] == "1"
    assert recorder.handled.wait(timeout=5), "the handler never ran"
    assert [m.ts for m in recorder.messages] == [ts]
    assert recorder.messages[0].text == "hello"
    assert recorder.handed == [(ThreadStore, FakeSlackClient, TEAM)]

    # Slack's retry of the same message, and the second event one mention produces, change nothing.
    # Proven without waiting on a clock: a later, distinct message is handled, and handlers run in
    # order, so had the duplicate been handled it would already be on the list.
    retry_headers = {**headers, "X-Slack-Retry-Num": "1", "X-Slack-Retry-Reason": "http_timeout"}
    assert client.post("/slack/events", content=body, headers=retry_headers).status_code == 200
    recorder.handled.clear()
    sentinel = f"{time.time() + 1:.6f}"
    body, headers = _signed(_event(ts=sentinel, text="after the retry"))
    assert client.post("/slack/events", content=body, headers=headers).status_code == 200
    assert recorder.handled.wait(timeout=5)
    assert [m.ts for m in recorder.messages] == [ts, sentinel]


def test_another_workspace_and_noise_are_answered_with_silence(channel_app):
    client, recorder = channel_app
    for envelope in (
        _event(team="T-other", ts="3.0"),
        {"type": "event_callback", "team_id": TEAM, "event": {"type": "reaction_added", "user": "U1"}},
        {
            "type": "event_callback",
            "team_id": TEAM,
            "event": {"type": "message", "subtype": "message_changed", "channel": "D1", "ts": "4.0", "user": "U1"},
        },
    ):
        body, headers = _signed(envelope)
        response = client.post("/slack/events", content=body, headers=headers)
        assert response.status_code == 200
        assert response.headers["x-slack-no-retry"] == "1"
    # A real message afterwards is the flush: once it has been handled, the ignored ones — which
    # would have run first — provably were not.
    sentinel = f"{time.time():.6f}"
    body, headers = _signed(_event(ts=sentinel))
    assert client.post("/slack/events", content=body, headers=headers).status_code == 200
    assert recorder.handled.wait(timeout=5)
    assert [m.ts for m in recorder.messages] == [sentinel]


def test_a_malformed_or_oversized_body_is_the_callers_error_not_a_500(channel_app, monkeypatch):
    client, recorder = channel_app
    body, headers = _signed(b"{not json")
    assert client.post("/slack/events", content=body, headers=headers).status_code == 400
    body, headers = _signed(b"[1, 2, 3]")
    assert client.post("/slack/events", content=body, headers=headers).status_code == 400
    monkeypatch.setenv("RAGBITS_MAX_REQUEST_BYTES", "16")
    body, headers = _signed(_event(ts="5.0"))
    assert client.post("/slack/events", content=body, headers=headers).status_code == 413
    assert recorder.messages == []


def test_the_channel_is_an_extension_with_its_schema_its_erase_hooks_and_its_part():
    """What ``app.add_channel(slack(...))`` installs (ADR 0168): no entry point creates it, so its
    tables and the erase hooks that keep a thread from outliving its conversation travel with it."""
    ext = slack(signing_secret="s", bot_token="xoxb", team_id=TEAM)
    assert ext.id == "slack"
    assert ext.schema is SCHEMA
    assert ext.channel is not None and ext.channel.mount is not None and ext.channel.start is not None
    assert ext.on_erase is not None and ext.on_tenant_erase is not None


@pytest.mark.parametrize("missing", ["signing_secret", "bot_token", "team_id"])
def test_a_missing_setting_is_refused_at_the_call_and_named(missing, monkeypatch):
    """No environment variable configures the channel: the environment is not read, and what the main
    file left out is a boot error naming the argument, not a webhook that half works."""
    monkeypatch.setenv("SLACK_TEAM_ID", TEAM)  # ignored — the library reads nothing from the environment
    settings = {"signing_secret": "s", "bot_token": "xoxb", "team_id": TEAM, missing: ""}
    with pytest.raises(ValueError, match=missing):
        slack(**settings)
