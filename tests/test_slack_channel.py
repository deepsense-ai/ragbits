"""The Slack channel's webhook half: Slack's signature is the credential on this route, the
``url_verification`` handshake is answered, one message is handled once however many times Slack
delivers it, another workspace is silence, and everything is acknowledged before anything runs.
Handling itself is the handler module's and is proven separately; here a recorder stands in."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time
import uuid
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.slack import SCHEMA, InboundMessage, Listener, SlackChannel, SlackSettings, slack
from rb2.slack.interactions import CONFIRM_TOOL, CONFIRMATION_EXPIRED, DELETE_ANSWER, delete_value
from rb2.slack.store import ThreadStore

SECRET = "test-signing-secret"
TEAM = "T-webhook"


class FakeSlackClient:
    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.deleted: list[tuple[str, str]] = []
        self.responses: list[str] = []
        self.acted = threading.Event()

    web = "the-web-client"

    async def bot_user_id(self) -> str:
        return "UBOT"

    async def post_message(self, *, channel, thread_ts, text, blocks=None) -> str:
        self.posts.append({"channel": channel, "thread_ts": thread_ts, "text": text})
        return "8.000"

    async def upload_file(self, *, channel, thread_ts, content, filename, title) -> None: ...

    async def post_ephemeral(self, *, channel, user, thread_ts, text, blocks=None) -> None: ...

    async def delete_message(self, *, channel, ts) -> None:
        self.deleted.append((channel, ts))
        self.acted.set()

    async def respond(
        self, response_url, *, text, replace_original=True, delete_original=False, thread_ts=None, blocks=None
    ) -> None:
        self.responses.append(text)
        self.acted.set()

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
        client.fake = fake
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


@pytest.mark.parametrize("route", ["/slack/events", "/slack/interactions"])
def test_an_unsigned_body_over_the_channels_cap_is_refused_even_without_a_length(channel_app, route):
    client, recorder = channel_app

    def chunks():
        for _ in range(8):
            yield b"x" * (1024 * 1024)

    response = client.post(route, content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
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


def test_an_unknown_task_display_mode_is_refused():
    with pytest.raises(ValueError, match="task_display_mode"):
        slack(signing_secret="s", bot_token="xoxb", team_id=TEAM, task_display_mode="cards")  # type: ignore[arg-type]


def test_whether_attachments_are_read_is_the_applications_upload_policy():
    """Read off the RagbitsApp at build, like the web composer's (ADR 0102); a bare build reads none."""
    channel = SlackChannel(SlackSettings(signing_secret="s", bot_token="xoxb", team_id=TEAM))
    assert channel.settings.uploads is False
    channel.extension().configure(SimpleNamespace(uploads_enabled=lambda: True))
    assert channel.settings.uploads is True


def _interaction(payload: dict, *, secret: str = SECRET) -> tuple[bytes, dict[str, str]]:
    # Slack gives every interaction its own trigger_id, so two clicks are never the same request.
    raw = urlencode({"payload": json.dumps({"trigger_id": uuid.uuid4().hex, **payload})}).encode()
    body, headers = _signed(raw, secret=secret)
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    return body, headers


def _click(*, team: str = TEAM, user: str = "U1", value: str) -> dict:
    return {
        "type": "block_actions",
        "team": {"id": team},
        "user": {"id": user, "team_id": team},
        "response_url": "https://hooks.slack.com/actions/T/1/x",
        "actions": [{"action_id": DELETE_ANSWER, "value": value}],
    }


def test_a_click_is_verified_like_an_event_and_handled_off_the_request(channel_app):
    client, _ = channel_app
    body, headers = _interaction(_click(value=delete_value(SECRET, "C1", "5.0", "U1")), secret="wrong")
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 401
    body, headers = _signed(b"payload=not-json")
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 400

    body, headers = _interaction(_click(value=delete_value(SECRET, "C1", "5.0", "U1")))
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    assert client.fake.acted.wait(timeout=5)
    assert client.fake.deleted == [("C1", "5.0")]


def test_a_click_from_another_workspace_is_silence(channel_app):
    client, _ = channel_app
    body, headers = _interaction(_click(team="T-other", value=delete_value(SECRET, "C1", "5.0", "U1")))
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    # Flushed by a real click: handlers run in order, so the ignored one would already show.
    body, headers = _interaction(_click(value=delete_value(SECRET, "C2", "6.0", "U1")))
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    assert client.fake.acted.wait(timeout=5)
    assert client.fake.deleted == [("C2", "6.0")]


def test_a_replayed_click_is_acknowledged_and_not_run_again(channel_app):
    client, _ = channel_app
    first, second = ("C-replay", f"{time.time()}"), ("C-replay", f"{time.time() + 1}")
    body, headers = _interaction(_click(value=delete_value(SECRET, *first, "U1")))
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    # Flushed by a real click: handlers run in order, so a second run of the replay would already show.
    body, headers = _interaction(_click(value=delete_value(SECRET, *second, "U1")))
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    deadline = time.time() + 5
    while len(client.fake.deleted) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert client.fake.deleted == [first, second]


# --- listeners on the same app (ADR 0178) -----------------------------------------------------------


class Standup(Listener):
    """Claims mentions about the standup, hears everything, and has one button."""

    def __init__(self) -> None:
        self.heard: list[tuple[str, str]] = []  # (event_id, the client it was handed)
        self.clicks: list[tuple[str, str]] = []
        self.done = threading.Event()
        self.actions = {"standup_approve": self.approve}

    def claims(self, event) -> bool:
        return "standup" in (event.get("text") or "")

    async def handle(self, envelope, slack) -> None:
        self.heard.append((envelope.get("event_id"), slack))
        self.done.set()

    async def approve(self, payload, action, slack) -> None:
        self.clicks.append((action["value"], slack))
        self.done.set()


@pytest.fixture
def with_listener(db_conn, monkeypatch):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    recorder, listener, fake = Recorder(), Standup(), FakeSlackClient()
    app = build_fastapi_app(
        adapters={},
        extensions={
            "slack": slack(
                signing_secret=SECRET,
                bot_token="xoxb-test",
                team_id=TEAM,
                client_factory=lambda token: fake,
                handler=recorder,
                listeners=[listener],
            ),
        },
        db=db_conn,
    )
    with TestClient(app) as client:
        yield client, recorder, listener


def test_a_listener_hears_every_event_once_and_may_claim_one_from_the_assistant(with_listener):
    client, recorder, listener = with_listener
    reaction = {
        "type": "event_callback",
        "team_id": TEAM,
        "event_id": f"Ev-r-{time.time()}",
        "event": {"type": "reaction_added", "user": "U1"},
    }
    body, headers = _signed(reaction)
    assert client.post("/slack/events", content=body, headers=headers).status_code == 200
    assert client.post("/slack/events", content=body, headers=headers).status_code == 200  # Slack's retry
    assert listener.done.wait(timeout=5)

    claimed = _event(ts=f"{time.time():.6f}", text="post the standup")
    body, headers = _signed(claimed)
    assert client.post("/slack/events", content=body, headers=headers).status_code == 200
    question = _event(ts=f"{time.time() + 1:.6f}", text="what is the plan?")
    body, headers = _signed(question)
    assert client.post("/slack/events", content=body, headers=headers).status_code == 200

    assert recorder.handled.wait(timeout=5)
    assert [m.text for m in recorder.messages] == ["what is the plan?"]  # the claimed mention is not answered
    deadline = time.time() + 5
    while len(listener.heard) < 3 and time.time() < deadline:
        time.sleep(0.01)
    assert sorted(event_id for event_id, _ in listener.heard) == sorted(
        [reaction["event_id"], claimed["event_id"], question["event_id"]]
    )
    assert {web for _, web in listener.heard} == {"the-web-client"}


def test_an_event_without_an_id_is_heard_by_no_listener(with_listener):
    client, _, listener = with_listener
    anonymous = {"type": "event_callback", "team_id": TEAM, "event": {"type": "reaction_added", "user": "U1"}}
    named = {**anonymous, "event_id": f"Ev-n-{time.time()}"}
    for event in (anonymous, named):
        body, headers = _signed(event)
        assert client.post("/slack/events", content=body, headers=headers).status_code == 200
    assert listener.done.wait(timeout=5)
    assert [event_id for event_id, _ in listener.heard] == [named["event_id"]]


def test_a_listeners_button_is_dispatched_to_it(with_listener):
    client, _, listener = with_listener
    payload = {
        "type": "block_actions",
        "team": {"id": TEAM},
        "user": {"id": "U1", "team_id": TEAM},
        "actions": [{"action_id": "standup_approve", "value": "v1"}],
    }
    body, headers = _interaction(payload)
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    assert listener.done.wait(timeout=5)
    assert listener.clicks == [("v1", "the-web-client")]


@pytest.mark.parametrize("action_id", ["ragbits_slack_mine", "dup"])
def test_a_reserved_or_doubled_action_id_is_refused_at_the_call(action_id):
    first, second = Listener(), Listener()
    first.actions = {action_id: Standup().approve}
    second.actions = {"dup": Standup().approve}
    with pytest.raises(ValueError, match=action_id):
        slack(signing_secret="s", bot_token="xoxb", team_id=TEAM, listeners=[first, second])


def test_a_confirm_click_reaches_the_resume_and_an_unknown_token_is_expired(channel_app):
    client, _ = channel_app
    payload = {
        "type": "block_actions",
        "team": {"id": TEAM},
        "user": {"id": "U1", "team_id": TEAM},
        "response_url": "https://hooks.slack.com/actions/T/1/x",
        "actions": [{"action_id": CONFIRM_TOOL, "value": "no-such-token"}],
    }
    body, headers = _interaction(payload)
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 200
    assert client.fake.acted.wait(timeout=5)
    assert client.fake.responses == [CONFIRMATION_EXPIRED]


async def test_work_beyond_the_cap_waits_and_is_closed_unstarted_when_cancelled():
    slots, started = asyncio.Semaphore(1), []

    async def work(name: str) -> None:
        started.append(name)
        await asyncio.sleep(10)

    first = asyncio.ensure_future(SlackChannel._in_slot(slots, work("first")))
    queued_work = work("queued")
    queued = asyncio.ensure_future(SlackChannel._in_slot(slots, queued_work))
    await asyncio.sleep(0)
    assert started == ["first"]

    queued.cancel()
    first.cancel()
    await asyncio.gather(first, queued, return_exceptions=True)
    assert started == ["first"]
    assert queued_work.cr_frame is None  # closed, never awaited
    assert not slots.locked()
