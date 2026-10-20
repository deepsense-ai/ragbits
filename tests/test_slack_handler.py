"""The Slack channel's handler, on a bare ``AgentRuntime`` and a fake Slack — no FastAPI anywhere,
which is what ADR 0034 promises a channel can be tested with.

What is pinned: who a message is for is the identity seam's answer and every refusal is said *in the
thread*; the account link's connection scope gates every message (ADR 0143); a thread is one conversation owned by
whoever started it, a second linked person joins it through a write share where the app allows reply
grants (raising a ``read`` the owner had set); the reply streams and falls back to one message; a busy
thread and a turn the runtime refuses are both told to the person; and the thread mapping is the
turn's identity in the history the web UI reads.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import Extension
from rb2.core.identity import Absent, IdentityOutcome, Principal, Rejected, Resolved
from rb2.core.limits import FixedWindowLimit
from rb2.core.runtime import AgentRuntime
from rb2.core.store import Permission
from rb2.shares import shares
from rb2.shares.store import ConversationShareStore
from rb2.slack import InboundMessage, SlackApiUnsupported, SlackSettings, ThreadStore, slack
from rb2.slack.account_link import slack_subject
from rb2.slack.handler import (
    ATTACHMENTS_ONLY,
    ATTACHMENTS_SKIPPED,
    BUSY,
    DEACTIVATED,
    NOT_FOUND,
    NOT_GRANTED,
    NOT_LINKED,
    NOT_YOURS,
    OTHER_TENANT,
    TOO_MANY,
    MessageHandler,
)

TEAM = "T-handler"
GATE = "connections:slack"
SETTINGS = SlackSettings(signing_secret="sig", bot_token="xoxb", team_id=TEAM, agent="stub", required_scope=GATE)

# --- fakes ----------------------------------------------------------------------------------------


class StubAdapter:
    """Streams a fixed reply in three deltas, with one tool call in the middle."""

    sdk = "stub"

    def __init__(self, reply: str = "Hello from the agent.") -> None:
        self.reply = reply

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        head, tail = self.reply[: len(self.reply) // 2], self.reply[len(self.reply) // 2 :]
        yield TextMessageContentEvent(message_id="m1", delta=head)
        yield ToolCallStartEvent(tool_call_id="t1", tool_call_name="lookup")
        yield ToolCallEndEvent(tool_call_id="t1")
        yield TextMessageContentEvent(message_id="m1", delta=tail)
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class SlowAdapter(StubAdapter):
    """Holds the turn open until released — for the one-turn-at-a-time gate."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        self.started.set()
        await self.release.wait()
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="done")
        yield TextMessageEndEvent(message_id="m1")
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class RecordingSlack:
    """Records everything the channel says; can refuse to stream."""

    def __init__(self, *, streaming: bool = True, fail_append: bool = False) -> None:
        self.streaming = streaming
        self.fail_append = fail_append
        self.posts: list[tuple[str, str, str]] = []  # (channel, thread_ts, text)
        self.streams: list[dict] = []  # {channel, thread_ts, recipient, chunks: [...], stopped}
        self.statuses: list[str] = []

    async def bot_user_id(self) -> str:
        return "UBOT"

    async def post_message(self, *, channel, thread_ts, text) -> None:
        self.posts.append((channel, thread_ts, text))

    async def start_stream(self, *, channel, thread_ts, recipient_team_id, recipient_user_id, text) -> str:
        if not self.streaming:
            raise SlackApiUnsupported("unknown_method")
        self.streams.append(
            {
                "channel": channel,
                "thread_ts": thread_ts,
                "recipient": (recipient_team_id, recipient_user_id),
                "chunks": [text],
                "stopped": False,
            }
        )
        return f"stream-{len(self.streams)}"

    async def append_stream(self, *, channel, ts, text) -> None:
        if self.fail_append:
            raise RuntimeError("msg_too_long")
        self.streams[int(ts.split("-")[1]) - 1]["chunks"].append(text)

    async def stop_stream(self, *, channel, ts, text) -> None:
        stream = self.streams[int(ts.split("-")[1]) - 1]
        stream["chunks"].append(text)
        stream["stopped"] = True

    async def set_status(self, *, channel, thread_ts, status) -> None:
        self.statuses.append(status)

    def streamed_text(self, index: int = 0) -> str:
        return "".join(self.streams[index]["chunks"])


class FakeLinked:
    """The identity contributor's request-free resolver, as the channel sees it."""

    def __init__(self) -> None:
        self.links: dict[tuple[str, str], Principal] = {}
        self.disabled: set[str] = set()

    async def principal_for(self, provider: str, subject: str) -> IdentityOutcome:
        if subject in self.disabled:
            return Rejected("User access is disabled", status_code=403)
        principal = self.links.get((provider, subject))
        return Resolved(principal) if principal else Absent()

    async def link(self, **kwargs) -> None:  # pragma: no cover — not exercised here
        raise NotImplementedError

    async def unlink(self, **kwargs) -> int:  # pragma: no cover
        return 0


class FakeScopes:
    """The scope source, as the channel sees it through the runtime: a principal holds
    ``connections:<role>`` for each of its roles — enough to grant or withhold the gate per person."""

    async def scopes_for(self, principal: Principal, db) -> frozenset[str]:
        return frozenset(f"connections:{role}" for role in principal.roles)


SCOPES = Extension(id="scopes", scope_source=FakeScopes)


# --- fixtures -------------------------------------------------------------------------------------


@pytest.fixture
def world(db_conn):
    """A runtime with the stub agent, rb2-shares installed, a fake identity contributor, a fake
    Slack, the channel's store and a handler with a generous cap."""
    tag = uuid.uuid4().hex[:8]
    linked = FakeLinked()
    runtime = AgentRuntime(
        db=db_conn,
        adapters={"stub": StubAdapter()},
        extensions={
            "scopes": SCOPES,
            # A thread participant's write share is a reply grant, which the app must allow (ADR 0152).
            "shares": shares(allow_reply_grants=True),
            "slack": slack(
                signing_secret="sig", bot_token="xoxb", team_id=TEAM, client_factory=lambda t: RecordingSlack()
            ),
        },
        linked_identities=[linked],
    )
    return {
        "tag": tag,
        "tenant": f"tenant-{tag}",
        "runtime": runtime,
        "linked": linked,
        "slack": RecordingSlack(),
        "store": ThreadStore(db_conn),
        "handler": MessageHandler(turn_cap=FixedWindowLimit(1000), append_interval_s=0.0),
    }


def _person(world, name: str, *, roles=("slack",), tenant: str | None = None) -> tuple[str, Principal]:
    """Link Slack user ``U-<name>`` to a principal of the world's tenant; returns (slack user id, principal)."""
    slack_user = f"U-{name}-{world['tag']}"
    principal = Principal(
        user_id=f"acct-{name}-{world['tag']}",
        tenant_key=tenant or world["tenant"],
        roles=list(roles),
        groups=list(roles),
    )
    world["linked"].links[("slack", slack_subject(TEAM, slack_user))] = principal
    return slack_user, principal


def _msg(
    world,
    user: str,
    text: str,
    *,
    ts: str,
    has_files: bool = False,
    thread_ts: str | None = None,
    channel: str | None = None,
    channel_type: str = "im",
    mention: bool = False,
) -> InboundMessage:
    return InboundMessage(
        team_id=TEAM,
        channel_id=channel or f"D-{world['tag']}",
        channel_type=channel_type,
        user_id=user,
        ts=ts,
        thread_ts=thread_ts or ts,
        text=text,
        is_mention=mention,
        has_files=has_files,
    )


async def _handle(world, msg: InboundMessage, *, slack: RecordingSlack | None = None) -> None:
    await world["handler"](world["runtime"], world["store"], slack or world["slack"], SETTINGS, msg)


# --- who is speaking, said in the thread -----------------------------------------------------------


async def test_a_person_nobody_linked_is_told_how_to_link_in_the_thread(world, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel")
    msg = _msg(world, "U-stranger", "hello?", ts="1.0")
    await _handle(world, msg)
    assert world["slack"].posts == [
        (msg.channel_id, "1.0", NOT_LINKED.format(project_url="https://ragbits.example.com/travel/"))
    ]
    assert world["slack"].streams == []
    assert await world["store"].get_thread(TEAM, msg.channel_id, "1.0") is None  # no conversation for a stranger


async def test_a_deactivated_person_is_told_so_and_gets_no_turn(world):
    user, _ = _person(world, "gone")
    world["linked"].disabled.add(slack_subject(TEAM, user))
    msg = _msg(world, user, "still there?", ts="1.0")
    await _handle(world, msg)
    assert [text for _, _, text in world["slack"].posts] == [DEACTIVATED]
    assert world["slack"].streams == []


async def test_without_the_scope_an_administrator_grants_there_is_no_turn(world):
    user, _ = _person(world, "ungranted", roles=())
    msg = _msg(world, user, "hello", ts="1.0")
    await _handle(world, msg)
    assert [text for _, _, text in world["slack"].posts] == [NOT_GRANTED]
    assert await world["store"].get_thread(TEAM, msg.channel_id, "1.0") is None


async def test_with_no_scope_source_the_gate_holds_everyone_out(db_conn, world):
    """ADR 0143 fails closed: a server that installs nothing deciding scopes answers nobody's
    message through a restricted link, rather than everybody's."""
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": StubAdapter()}, extensions={}, linked_identities=[world["linked"]]
    )
    user, _ = _person(world, "alice")
    await _handle(world, _msg(world, user, "hello", ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [NOT_GRANTED]


async def test_the_turn_cap_is_the_web_channels_too(world):
    world["handler"] = MessageHandler(turn_cap=FixedWindowLimit(1), append_interval_s=0.0)
    user, _ = _person(world, "chatty")
    await _handle(world, _msg(world, user, "one", ts="1.0"))
    await _handle(world, _msg(world, user, "two", ts="2.0"))
    assert len(world["slack"].streams) == 1
    assert [text for _, _, text in world["slack"].posts] == [TOO_MANY]


async def test_a_reply_in_a_channel_thread_the_bot_was_never_part_of_is_silence(world):
    user, _ = _person(world, "bystander")
    msg = _msg(
        world, user, "as I was saying", ts="5.0", thread_ts="4.0", channel=f"C-{world['tag']}", channel_type="channel"
    )
    await _handle(world, msg)
    assert world["slack"].posts == [] and world["slack"].streams == []


# --- the thread is the conversation ---------------------------------------------------------------


async def test_a_first_message_opens_a_conversation_owned_by_its_author_and_streams_the_reply(world):
    user, principal = _person(world, "alice")
    msg = _msg(world, user, "What is the plan?", ts="1.000")
    await _handle(world, msg)

    slack = world["slack"]
    assert slack.posts == []
    (stream,) = slack.streams
    assert (stream["channel"], stream["thread_ts"], stream["recipient"]) == (msg.channel_id, "1.000", (TEAM, user))
    assert slack.streamed_text() == "Hello from the agent." and stream["stopped"]
    assert slack.statuses[0] == "is thinking…" and "is using lookup…" in slack.statuses and slack.statuses[-1] == ""

    thread = await world["store"].get_thread(TEAM, msg.channel_id, "1.000")
    assert thread is not None and (thread.owner_user_id, thread.tenant_id) == (principal.user_id, principal.tenant_key)
    payload = await world["runtime"].read_conversation(principal, thread.conversation_id)
    assert payload is not None and payload["owned"] and payload["permission"] == "write"
    # The conversation says where it started — the row carries the first turn's channel, and the
    # web UI's listing and replay both read it (the console shows it as a column).
    assert payload["channel"] == "slack"
    listed = await world["runtime"].list_conversations(principal)
    assert [c["channel"] for c in listed["conversations"] if c["conversation_id"] == thread.conversation_id] == [
        "slack"
    ]
    (turn,) = payload["turns"]
    assert turn["user"]["content"] == "What is the plan?"
    assert "author_user_id" not in turn["user"]  # the owner's own turn carries no author
    assert any(e.get("type") == "TEXT_MESSAGE_CONTENT" for e in turn["events"])


async def test_a_second_linked_person_joins_the_thread_through_a_write_share(world, db_conn):
    alice, alice_p = _person(world, "alice")
    bob, bob_p = _person(world, "bob")
    channel = f"C-{world['tag']}"
    await _handle(world, _msg(world, alice, "start", ts="1.0", channel=channel, channel_type="channel", mention=True))
    await _handle(
        world, _msg(world, bob, "and then?", ts="2.0", thread_ts="1.0", channel=channel, channel_type="channel")
    )

    thread = await world["store"].get_thread(TEAM, channel, "1.0")
    assert thread is not None and thread.owner_user_id == alice_p.user_id
    assert len(world["slack"].streams) == 2
    shares = ConversationShareStore(db_conn, allow_reply_grants=True)
    assert (
        shares.effective_permission(thread.tenant_id, thread.conversation_id, bob_p.user_id, is_owner=False)
        is Permission.WRITE
    )

    payload = await world["runtime"].read_conversation(bob_p, thread.conversation_id)
    assert payload is not None and payload["permission"] == "write" and not payload["owned"]
    turns = payload["turns"]
    assert len(turns) == 2
    assert "author_user_id" not in turns[0]["user"]
    assert turns[1]["user"]["author_user_id"] == bob_p.user_id


async def test_a_persons_earlier_read_is_raised_to_write_when_they_reply_in_the_thread(world, db_conn):
    """Whoever replies in the thread writes as the starter does (the user's decision): a `read` the
    owner had set — or an org link's read — is raised, not honoured as a refusal."""
    alice, alice_p = _person(world, "alice")
    bob, bob_p = _person(world, "bob")
    await _handle(world, _msg(world, alice, "start", ts="1.0"))
    thread = await world["store"].get_thread(TEAM, f"D-{world['tag']}", "1.0")
    shares = ConversationShareStore(db_conn, allow_reply_grants=True)
    assert shares.create_share(
        thread.tenant_id, thread.conversation_id, bob_p.user_id, alice_p.user_id, Permission.READ
    )

    await _handle(world, _msg(world, bob, "let me in", ts="2.0", thread_ts="1.0"))
    assert world["slack"].posts == []
    assert len(world["slack"].streams) == 2
    assert (
        shares.effective_permission(thread.tenant_id, thread.conversation_id, bob_p.user_id, is_owner=False)
        is Permission.WRITE
    )
    payload = await world["runtime"].read_conversation(bob_p, thread.conversation_id)
    assert payload["turns"][1]["user"]["author_user_id"] == bob_p.user_id


async def test_without_ragbits_shares_only_the_starter_may_continue(db_conn, world):
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": StubAdapter()}, extensions={"scopes": SCOPES}, linked_identities=[world["linked"]]
    )
    alice, _ = _person(world, "alice")
    bob, _ = _person(world, "bob")
    await _handle(world, _msg(world, alice, "start", ts="1.0"))
    await _handle(world, _msg(world, bob, "me too", ts="2.0", thread_ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [NOT_YOURS]
    assert len(world["slack"].streams) == 1


async def test_a_thread_of_another_tenant_is_refused(world):
    alice, _ = _person(world, "alice")
    carol, _ = _person(world, "carol", tenant=f"other-{world['tag']}")
    await _handle(world, _msg(world, alice, "start", ts="1.0"))
    await _handle(world, _msg(world, carol, "hi", ts="2.0", thread_ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [OTHER_TENANT]


# --- rendering ------------------------------------------------------------------------------------


async def test_where_slack_does_not_stream_the_reply_is_one_message(world):
    user, _ = _person(world, "alice")
    slack = RecordingSlack(streaming=False)
    await _handle(world, _msg(world, user, "hi", ts="1.0"), slack=slack)
    assert slack.streams == []
    assert [text for _, _, text in slack.posts] == ["Hello from the agent."]


async def test_a_turn_the_runtime_refuses_is_told_in_the_thread(world):
    """An unknown agent is refused before the stream with a RUN_ERROR the renderer relays."""
    user, _ = _person(world, "alice")
    settings = SlackSettings(
        signing_secret="sig", bot_token="xoxb", team_id=TEAM, agent="no-such-agent", required_scope=GATE
    )
    msg = _msg(world, user, "hi", ts="1.0")
    await world["handler"](world["runtime"], world["store"], world["slack"], settings, msg)
    said = world["slack"].streamed_text() if world["slack"].streams else " ".join(t for _, _, t in world["slack"].posts)
    assert "unknown agent adapter: no-such-agent" in said


async def test_a_busy_thread_is_told_to_try_again(db_conn, world):
    slow = SlowAdapter()
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": slow}, extensions={"scopes": SCOPES}, linked_identities=[world["linked"]]
    )
    user, _ = _person(world, "alice")
    first = asyncio.create_task(_handle(world, _msg(world, user, "one", ts="1.0")))
    await asyncio.wait_for(slow.started.wait(), timeout=5)
    await _handle(world, _msg(world, user, "two", ts="2.0", thread_ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [BUSY]
    slow.release.set()
    await asyncio.wait_for(first, timeout=5)
    assert world["slack"].streamed_text() == "done"


def test_run_errors_are_worded_for_the_person():
    """What the runtime says on the wire (`not_found`, `conversation_busy`) is a client code; what the
    person reads in the thread is a sentence."""
    from ag_ui.core import RunErrorEvent
    from rb2.slack.handler import _error_text

    assert _error_text(RunErrorEvent(message="conversation not found", code="not_found")) == NOT_FOUND
    assert _error_text(RunErrorEvent(message="x", code="conversation_busy")) == BUSY
    assert _error_text(RunErrorEvent(message="the model timed out", code="internal_error")) == "the model timed out"


async def test_a_refusal_costs_nobody_a_turn(db_conn, world):
    """The cap is charged last, for a message about to run: Bob's refused reply in Alice's thread
    (no rb2-shares here) must not spend the one turn his own question then needs."""
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": StubAdapter()}, extensions={"scopes": SCOPES}, linked_identities=[world["linked"]]
    )
    world["handler"] = MessageHandler(turn_cap=FixedWindowLimit(1), append_interval_s=0.0)
    alice, _ = _person(world, "alice")
    bob, _ = _person(world, "bob")
    await _handle(world, _msg(world, alice, "start", ts="1.0"))
    await _handle(world, _msg(world, bob, "me too", ts="2.0", thread_ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [NOT_YOURS]
    await _handle(world, _msg(world, bob, "my own question", ts="3.0", channel=f"D-bob-{world['tag']}"))
    assert [text for _, _, text in world["slack"].posts] == [NOT_YOURS]  # no TOO_MANY
    assert len(world["slack"].streams) == 2


async def test_the_dev_principal_is_not_asked_for_a_scope(world):
    """Under the no-auth hatch every message is the one synthetic principal, which holds nothing by
    construction; the gate has nothing to read and lets the message through, as the web UI does."""
    user = f"U-dev-{world['tag']}"
    world["linked"].links[("slack", slack_subject(TEAM, user))] = Principal(
        user_id="dev", tenant_key=world["tenant"], anonymous=True
    )
    await _handle(world, _msg(world, user, "hello", ts="1.0"))
    assert world["slack"].posts == []
    assert len(world["slack"].streams) == 1


async def test_a_stream_that_breaks_is_closed_and_the_rest_is_posted_plainly(world):
    """Slack must not be left showing a message stuck in its streaming state: the broken stream is
    stopped best-effort and the undelivered text arrives as an ordinary message."""
    user, _ = _person(world, "alice")
    slack = RecordingSlack(fail_append=True)
    await _handle(world, _msg(world, user, "hi", ts="1.0"), slack=slack)
    (stream,) = slack.streams
    assert stream["stopped"]
    delivered = "".join(stream["chunks"]) + "".join(text for _, _, text in slack.posts)
    assert delivered == "Hello from the agent."
    assert slack.posts, "the remainder must arrive as a plain message"


async def test_a_message_with_attachments_is_answered_for_its_text_and_says_so(world):
    user, _ = _person(world, "alice")
    await _handle(world, _msg(world, user, "what is in the attached plan?", ts="1.0", has_files=True))
    assert [text for _, _, text in world["slack"].posts] == [ATTACHMENTS_SKIPPED]
    assert len(world["slack"].streams) == 1

    await _handle(world, _msg(world, user, "", ts="2.0", has_files=True))
    assert [text for _, _, text in world["slack"].posts][-1] == ATTACHMENTS_ONLY
    assert len(world["slack"].streams) == 1  # nothing to run
