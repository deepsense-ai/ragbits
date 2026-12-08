"""The Slack channel's native agent experience at the webhook: Slack's Stop cancels the reply that is
running — not a cosmetic status change — for the person who started it and nobody else, once
however often Slack delivers it, and leaves the session out of ``processing``; a Stop from another
workspace, or for a thread the channel never answered in, touches nothing; opening the Messages tab
sets the suggested prompts; and the generated manifest declares the agent experience — or, asked
to, keeps an existing app on the legacy one, since Slack never lets an app move back."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.slack import SuggestedPrompt, current_turn, slack
from rb2.slack.manifest import AGENT_VIEW_EVENTS, SESSION_EVENTS, app_manifest

SECRET = "native-signing-secret"
TEAM = "T-native"
WAIT_S = 5


class NativeFake:
    """A Slack client with both protocols, recording what the channel asked of Slack."""

    web = "the-web-client"

    def __init__(self) -> None:
        self.sessions: list[tuple[str, str, str]] = []
        self.ephemerals: list[dict] = []
        self.prompts: list[dict] = []
        self.statuses: list[str] = []
        self.called = threading.Event()

    async def bot_user_id(self) -> str:
        return "UBOT"

    async def post_message(self, *, channel, thread_ts, text, blocks=None) -> str:
        return "8.000"

    async def upload_file(self, **kwargs) -> None: ...

    async def post_ephemeral(self, *, channel, user, thread_ts, text, blocks=None) -> None:
        self.ephemerals.append({"channel": channel, "user": user, "thread_ts": thread_ts, "text": text})
        self.called.set()

    async def delete_message(self, **kwargs) -> None: ...

    async def respond(
        self, response_url, *, text, replace_original=True, delete_original=False, thread_ts=None, blocks=None
    ) -> None: ...

    async def download_file(self, url, *, max_bytes): ...

    async def start_stream(self, **kwargs) -> str:
        return "9.000"

    async def append_stream(self, **kwargs) -> None: ...

    async def stop_stream(self, **kwargs) -> None: ...

    async def set_status(self, *, channel, thread_ts, status) -> None:
        self.statuses.append(status)

    async def set_session_status(self, *, channel, thread_ts, status, title=None, initiator_user_id=None):
        self.sessions.append((channel, thread_ts, status))
        self.called.set()
        return status

    async def rename_session(self, **kwargs) -> None: ...

    async def set_suggested_prompts(self, *, channel, prompts, title=None, thread_ts=None) -> None:
        self.prompts.append({"channel": channel, "prompts": [p.payload() for p in prompts], "title": title})
        self.called.set()

    async def open_stream(self, **kwargs) -> str:
        return "9.000"

    async def append_chunks(self, **kwargs) -> None: ...

    async def close_stream(self, **kwargs) -> None: ...

    async def update_message(self, **kwargs) -> None: ...


class Working:
    """A handler that starts its turn's session, then works until it is cancelled — or, for a
    thread named in ``answer``, records the thread as the channel's and returns at once."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.cancelled = threading.Event()
        self.answered = threading.Event()
        self.answer: set[str] = set()
        self.turns: list = []

    async def __call__(self, runtime, store, client, settings, msg) -> None:
        if msg.thread_ts in self.answer:
            await store.get_or_create_thread(
                msg.team_id, msg.channel_id, msg.thread_ts, tenant_id="t", owner_user_id="u"
            )
            self.answered.set()
            return
        turn = current_turn()
        self.turns.append(turn)
        await turn.session.processing()
        self.started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


@pytest.fixture
def native_app(db_conn, monkeypatch):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    fake, handler = NativeFake(), Working()
    app = build_fastapi_app(
        adapters={},
        extensions={
            "slack": slack(
                signing_secret=SECRET,
                bot_token="xoxb-test",
                team_id=TEAM,
                client_factory=lambda token: fake,
                handler=handler,
                suggested_prompts=[("Plan", "Plan my week")],
                suggested_prompts_title="Try one",
            ),
        },
        db=db_conn,
    )
    with TestClient(app) as client:
        yield client, fake, handler


def _post(client: TestClient, envelope: dict) -> int:
    raw = json.dumps(envelope).encode()
    ts = str(int(time.time()))
    signature = "v0=" + hmac.new(SECRET.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": signature, "Content-Type": "application/json"}
    return client.post("/slack/events", content=raw, headers=headers).status_code


def _message(ts: str, *, user: str = "U1") -> dict:
    return {
        "type": "event_callback",
        "team_id": TEAM,
        "event_id": f"Ev-msg-{ts}",
        "event": {"type": "message", "channel": "D1", "channel_type": "im", "user": user, "ts": ts, "text": "hi"},
    }


def _stop(thread_ts: str, *, user: str = "U1", team: str = TEAM, event_id: str = "Ev-stop") -> dict:
    return {
        "type": "event_callback",
        "team_id": team,
        "event_id": event_id,
        "event": {
            "type": "agent_session_stopped",
            "channel": "D1",
            "user": user,
            "thread_ts": thread_ts,
            "streaming_message_ts": ["9.000"],
        },
    }


def _wait_for(predicate, timeout: float = WAIT_S) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_stop_cancels_the_running_reply_and_takes_the_session_out_of_processing(native_app) -> None:
    client, fake, handler = native_app
    assert _post(client, _message("11.000")) == 200
    assert handler.started.wait(WAIT_S)
    assert _post(client, _stop("11.000", event_id="Ev-stop-11.000")) == 200
    assert handler.cancelled.wait(WAIT_S)
    assert _wait_for(lambda: fake.sessions[-1:] == [("D1", "11.000", "active")])
    assert fake.sessions[0] == ("D1", "11.000", "processing")
    assert "processing" not in [status for *_, status in fake.sessions[1:]]
    turn = handler.turns[0]
    assert turn.stop.by.user_id == "U1" and turn.stream_stopped("9.000")


def test_a_redelivered_stop_is_handled_once(native_app) -> None:
    client, fake, handler = native_app
    _post(client, _message("12.000"))
    assert handler.started.wait(WAIT_S)
    assert _post(client, _stop("12.000", event_id="Ev-stop-12.000")) == 200
    assert handler.cancelled.wait(WAIT_S)
    assert _wait_for(lambda: ("D1", "12.000", "active") in fake.sessions)
    sent = len(fake.sessions)
    assert _post(client, _stop("12.000", event_id="Ev-stop-12.000")) == 200
    time.sleep(0.1)
    assert len(fake.sessions) == sent


def test_someone_else_pressing_stop_is_told_and_the_reply_runs_on(native_app) -> None:
    client, fake, handler = native_app
    _post(client, _message("13.000", user="U1"))
    assert handler.started.wait(WAIT_S)
    assert _post(client, _stop("13.000", user="U2", event_id="Ev-stop-u2-13.000")) == 200
    assert _wait_for(lambda: fake.ephemerals)
    assert fake.ephemerals == [
        {"channel": "D1", "user": "U2", "thread_ts": "13.000", "text": "Only <@U1> can stop this reply."}
    ]
    assert not handler.cancelled.is_set() and not handler.turns[0].stopped
    # The person who started it still can.
    assert _post(client, _stop("13.000", event_id="Ev-stop-13.000")) == 200
    assert handler.cancelled.wait(WAIT_S)


def test_a_stop_from_another_workspace_is_ignored(native_app) -> None:
    client, fake, handler = native_app
    _post(client, _message("14.000"))
    assert handler.started.wait(WAIT_S)
    assert _post(client, _stop("14.000", team="T-elsewhere", event_id="Ev-stop-x-14.000")) == 200
    time.sleep(0.1)
    assert not handler.cancelled.is_set() and fake.ephemerals == []
    assert _post(client, _stop("14.000", event_id="Ev-stop-14.000")) == 200
    assert handler.cancelled.wait(WAIT_S)


def test_a_stop_after_the_reply_settles_a_thread_of_ours_and_leaves_others_alone(native_app) -> None:
    client, fake, handler = native_app
    # Not a thread the channel answered in (a listener's, say): untouched.
    assert _post(client, _stop("55.000", event_id="Ev-stop-55")) == 200
    time.sleep(0.1)
    assert fake.sessions == []
    # One of ours, after a restart lost its turn: taken out of processing.
    handler.answer.add("65.000")
    _post(client, _message("65.000"))
    assert handler.answered.wait(WAIT_S)
    assert _post(client, _stop("65.000", event_id="Ev-stop-65")) == 200
    assert _wait_for(lambda: fake.sessions == [("D1", "65.000", "active")])


def test_opening_the_messages_tab_sets_the_suggested_prompts(native_app) -> None:
    client, fake, _ = native_app
    opened = {
        "type": "event_callback",
        "team_id": TEAM,
        "event_id": "Ev-home-6",
        "event": {"type": "app_home_opened", "channel": "D1", "user": "U1", "tab": "messages"},
    }
    assert _post(client, opened) == 200
    assert _wait_for(lambda: fake.prompts)
    assert fake.prompts == [
        {"channel": "D1", "prompts": [{"title": "Plan", "message": "Plan my week"}], "title": "Try one"}
    ]


def test_the_manifest_declares_the_agent_experience_unless_an_app_keeps_the_legacy_one(monkeypatch) -> None:
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/")
    agent = app_manifest(name="A", user_scopes=(), suggested_prompts=[SuggestedPrompt("Plan", "Plan my week")])
    assert agent["features"]["agent_view"]["agent_description"]
    assert "suggested_prompts" not in agent["features"]["agent_view"]
    assert "assistant_view" not in agent["features"]
    events = agent["settings"]["event_subscriptions"]["bot_events"]
    assert set(SESSION_EVENTS) | set(AGENT_VIEW_EVENTS) <= set(events)
    assert {"assistant:write", "chat:write"} <= set(agent["oauth_config"]["scopes"]["bot"])

    legacy = app_manifest(
        name="A", user_scopes=(), experience="assistant", suggested_prompts=[SuggestedPrompt("Plan", "Plan my week")]
    )
    assert "agent_view" not in legacy["features"] and legacy["features"]["assistant_view"]["assistant_description"]
    assert legacy["features"]["assistant_view"]["suggested_prompts"] == [{"title": "Plan", "message": "Plan my week"}]
    legacy_events = legacy["settings"]["event_subscriptions"]["bot_events"]
    assert set(SESSION_EVENTS) <= set(legacy_events) and not set(AGENT_VIEW_EVENTS) & set(legacy_events)

    with pytest.raises(ValueError):
        app_manifest(name="A", user_scopes=(), experience="sidebar")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        slack(suggested_prompts=[("a", "b")] * 5)


async def test_stop_cancels_a_real_turn_through_todays_message_handler(db_conn) -> None:
    """The channel's own ``_handle`` around the shipped ``MessageHandler`` and a real runtime: the
    adapter's run is torn down, and the conversation is free for the next message at once."""
    import uuid

    from ag_ui.core import RunStartedEvent
    from rb2.core.limits import FixedWindowLimit
    from rb2.core.principal import Principal
    from rb2.core.runtime import AgentRuntime
    from rb2.slack import InboundMessage, MessageHandler, SlackChannel, StopOutcome
    from rb2.slack.account_link import slack_subject
    from test_slack_handler import SCOPES, SETTINGS, FakeLinked, RecordingSlack, StubAdapter

    class Holding(StubAdapter):
        def __init__(self) -> None:
            super().__init__("Answered after all.")
            self.hold = True
            self.started, self.torn_down = asyncio.Event(), asyncio.Event()

        async def _gen(self, ctx):
            if not self.hold:
                async for event in super()._gen(ctx):
                    yield event
                return
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            self.started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.torn_down.set()
                raise

    tag = uuid.uuid4().hex[:8]
    adapter, linked, fake = Holding(), FakeLinked(), RecordingSlack()
    user = f"U-stopper-{tag}"
    linked.links[("slack", slack_subject(SETTINGS.team_id, user))] = Principal(
        user_id=f"acct-{tag}", tenant_key=f"tenant-{tag}", roles=["slack"], groups=["slack"]
    )
    runtime = AgentRuntime(
        db=db_conn, adapters={"stub": adapter}, extensions={"scopes": SCOPES}, linked_identities=[linked]
    )
    channel = SlackChannel(
        SETTINGS,
        client_factory=lambda tokens: fake,
        handler=MessageHandler(turn_cap=FixedWindowLimit(1000), append_interval_s=0.0),
    )

    def message(ts: str) -> InboundMessage:
        return InboundMessage(
            team_id=SETTINGS.team_id,
            channel_id=f"D-{tag}",
            channel_type="im",
            user_id=user,
            ts=ts,
            thread_ts="1.0",
            text="plan my week",
            is_mention=False,
        )

    first = message("1.0")
    running = asyncio.ensure_future(channel._handle(runtime, first))
    await asyncio.wait_for(adapter.started.wait(), WAIT_S)
    assert channel.turns.request_stop(first.thread_key, first.sender) is StopOutcome.STOPPED
    await asyncio.wait_for(running, WAIT_S)
    assert adapter.torn_down.is_set() and len(channel.turns) == 0

    adapter.hold = False
    await asyncio.wait_for(channel._handle(runtime, message("2.0")), WAIT_S)
    assert "Answered after all." in "".join(fake.streamed_text(i) for i in range(len(fake.streams)))
