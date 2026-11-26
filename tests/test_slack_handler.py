"""The Slack channel's handler, on a bare ``AgentRuntime`` and a fake Slack — no FastAPI anywhere,
which is what ADR 0034 promises a channel can be tested with.

What is pinned: who a message is for is the identity seam's answer and every refusal is said *in the
thread*; the account link's connection scope gates every message (ADR 0143); a DM thread is one
conversation owned by whoever started it and nobody else continues it; the reply streams and falls back
to one message; a busy thread and a turn the runtime refuses are both told to the person; and the
thread mapping is the turn's identity in the history the web UI reads. Shared locations — channels and
group DMs, which run as their own account (ADR 0197) — are ``test_slack_locations.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid

import pytest
from ag_ui.core import (
    Interrupt,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from cryptography.fernet import Fernet
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.artifacts import UploadLimits
from rb2.core.extension import Extension, Policy
from rb2.core.identity import Absent, IdentityOutcome, Principal, Rejected, Resolved
from rb2.core.limits import FixedWindowLimit
from rb2.core.runtime import AgentRuntime
from rb2.memory import FernetMemoryCipher, MemoryPolicy, explicit_request_extractor, memory
from rb2.shares import shares
from rb2.slack import InboundMessage, SlackApiUnsupported, SlackSettings, ThreadStore, slack
from rb2.slack.account_link import slack_subject
from rb2.slack.client import Download, DownloadTooLarge
from rb2.slack.events import SlackFile
from rb2.slack.handler import (
    ATTACHMENTS_ONLY,
    ATTACHMENTS_SKIPPED,
    ATTACHMENTS_UNREADABLE,
    BUSY,
    DEACTIVATED,
    NOT_GRANTED,
    NOT_LINKED,
    NOT_YOURS,
    OTHER_TENANT,
    TOO_MANY,
    MessageHandler,
)
from rb2.slack.i18n import tr
from rb2.slack.interactions import (
    CANCEL_TOOL,
    CONFIRM_TOOL,
    CONFIRMATION_EXPIRED,
    CONFIRMED,
    DECLINED,
    DELETE_ANSWER,
    FORGET,
    MEMORY_DISMISSED,
    MEMORY_EXPIRED,
    NOT_THE_ASKER_NAMED,
    REMEMBER,
    delete_answer,
    delete_value,
    read_delete_value,
)
from rb2.slack.locations import LOCATION_PROVIDER, location_subject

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


class RecordingAdapter(StubAdapter):
    """The stub that keeps every run input it was handed."""

    def __init__(self, reply: str = "Hello from the agent.") -> None:
        super().__init__(reply)
        self.inputs: list = []

    def stream(self, ctx):
        self.inputs.append(ctx.run_input)
        return self._gen(ctx)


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

    def __init__(
        self, *, streaming: bool = True, fail_append: bool = False, uploads: bool = True, expired: bool = False
    ) -> None:
        self.streaming = streaming
        self.fail_append = fail_append
        self.expired = expired  # Slack finalised the stream on its own: closing it fails
        self.uploads_work = uploads
        self.posts: list[tuple[str, str, str]] = []  # (channel, thread_ts, text)
        self.blocks: list[list[dict] | None] = []  # the blocks of each post, in order
        self.uploads: list[dict] = []  # {channel, thread_ts, content, filename, title}
        self.streams: list[dict] = []  # {channel, thread_ts, recipient, chunks: [...], stopped}
        self.statuses: list[str] = []
        self.files: dict[str, Download] = {}  # url -> what a download of it answers
        self.downloads: list[str] = []
        self.ephemerals: list[dict] = []
        self.deleted: list[tuple[str, str]] = []
        self.responses: list[dict] = []

    def buttons(self, index: int = -1) -> dict[str, str]:
        """``{action_id: value}`` of the buttons in one control — an ephemeral one, or, in a person's
        own DM where a confirmation is one posted message, the last posted message with buttons."""
        controls = [e["blocks"] for e in self.ephemerals if any(b["type"] == "actions" for b in e["blocks"] or [])]
        if not controls:
            controls = [b for b in self.blocks if b and any(block["type"] == "actions" for block in b)]
        if not controls:
            return {}
        actions = [block for block in controls[index] if block["type"] == "actions"]
        return {element["action_id"]: element["value"] for block in actions for element in block["elements"]}

    async def bot_user_id(self) -> str:
        return "UBOT"

    async def post_message(self, *, channel, thread_ts, text, blocks=None) -> str:
        self.posts.append((channel, thread_ts, text))
        self.blocks.append(blocks)
        return f"post-{len(self.posts)}"

    async def post_ephemeral(self, *, channel, user, thread_ts, text, blocks=None) -> None:
        self.ephemerals.append(
            {"channel": channel, "user": user, "thread_ts": thread_ts, "text": text, "blocks": blocks}
        )

    async def delete_message(self, *, channel, ts) -> None:
        self.deleted.append((channel, ts))

    async def respond(
        self, response_url, *, text, replace_original=True, delete_original=False, thread_ts=None, blocks=None
    ) -> None:
        response = {"url": response_url, "text": text, "replace_original": replace_original}
        if blocks is not None:
            response["blocks"] = blocks
        self.responses.append({**response, "deleted": True} if delete_original else response)

    async def download_file(self, url, *, max_bytes) -> Download:
        self.downloads.append(url)
        download = self.files[url]
        if len(download.data) > max_bytes:
            raise DownloadTooLarge(url)
        return download

    async def upload_file(self, *, channel, thread_ts, content, filename, title) -> None:
        if not self.uploads_work:
            raise RuntimeError("missing_scope")
        self.uploads.append(
            {"channel": channel, "thread_ts": thread_ts, "content": content, "filename": filename, "title": title}
        )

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
        if self.expired:
            from rb2.slack.client import StreamNotOpen

            raise StreamNotOpen("message_not_in_streaming_state")
        if self.fail_append:
            raise RuntimeError("msg_too_long")
        self.streams[int(ts.split("-")[1]) - 1]["chunks"].append(text)

    async def stop_stream(self, *, channel, ts, text) -> None:
        if self.expired:
            from rb2.slack.client import StreamNotOpen

            raise StreamNotOpen("message_not_in_streaming_state")
        stream = self.streams[int(ts.split("-")[1]) - 1]
        stream["chunks"].append(text)
        stream["stopped"] = True

    async def set_status(self, *, channel, thread_ts, status) -> None:
        self.statuses.append(status)

    def streamed_text(self, index: int = 0) -> str:
        return "".join(self.streams[index]["chunks"])


class FakeLinked:
    """The identity contributor's request-free resolver, as the channel sees it — a location's account
    is one more link, under the location provider."""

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


SCOPES = Extension(id="scopes", policy=Policy(scope_source=FakeScopes))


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


async def _enable_location(world, channel: str) -> Principal:
    """An enabled location: its row in the channel's store and its account behind the seam."""
    principal = Principal(user_id=f"acct-location-{channel}", tenant_key=world["tenant"], kind="service_account")
    world["linked"].links[(LOCATION_PROVIDER, location_subject(TEAM, channel))] = principal
    await world["store"].put_location(
        TEAM,
        channel,
        account_id=principal.user_id,
        tenant_id=principal.tenant_key,
        channel_type="channel",
        name="general",
        by="ops@example.com",
    )
    return principal


def _msg(
    world,
    user: str,
    text: str,
    *,
    ts: str,
    has_files: bool = False,
    files: tuple = (),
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
        has_files=has_files or bool(files),
        files=files,
    )


async def _handle(world, msg: InboundMessage, *, slack: RecordingSlack | None = None) -> None:
    await world["handler"](world["runtime"], world["store"], slack or world["slack"], SETTINGS, msg)


# --- who is speaking, said in the thread -----------------------------------------------------------


async def test_a_person_nobody_linked_is_told_how_to_link_in_the_thread(world, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel")
    msg = _msg(world, "U-stranger", "hello?", ts="1.0")
    await _handle(world, msg)
    assert world["slack"].posts == [(msg.channel_id, "1.0", tr(NOT_LINKED))]
    [button] = [e for b in world["slack"].blocks[0] if b["type"] == "actions" for e in b["elements"]]
    assert button["url"] == "https://ragbits.example.com/travel/?open=connections"
    assert world["slack"].streams == []
    assert await world["store"].get_thread(TEAM, msg.channel_id, "1.0") is None  # no conversation for a stranger


async def test_a_deactivated_person_is_told_so_and_gets_no_turn(world):
    user, _ = _person(world, "gone")
    world["linked"].disabled.add(slack_subject(TEAM, user))
    msg = _msg(world, user, "still there?", ts="1.0")
    await _handle(world, msg)
    assert [text for _, _, text in world["slack"].posts] == [tr(DEACTIVATED)]
    assert world["slack"].streams == []


async def test_without_the_scope_an_administrator_grants_there_is_no_turn(world):
    user, _ = _person(world, "ungranted", roles=())
    msg = _msg(world, user, "hello", ts="1.0")
    await _handle(world, msg)
    assert [text for _, _, text in world["slack"].posts] == [tr(NOT_GRANTED).format(scope="connections:slack")]
    assert await world["store"].get_thread(TEAM, msg.channel_id, "1.0") is None


async def test_with_no_scope_source_the_gate_holds_everyone_out(db_conn, world):
    """ADR 0143 fails closed: a server that installs nothing deciding scopes answers nobody's
    message through a restricted link, rather than everybody's."""
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": StubAdapter()}, extensions={}, linked_identities=[world["linked"]]
    )
    user, _ = _person(world, "alice")
    await _handle(world, _msg(world, user, "hello", ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [tr(NOT_GRANTED).format(scope="connections:slack")]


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
    from rb2.slack.renderer import NOT_FOUND
    from rb2.slack.renderer import error_text as _error_text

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
    parts = ["".join(stream["chunks"]), *(text for _, _, text in slack.posts)]
    assert " ".join(part.strip() for part in parts if part.strip()) == "Hello from the agent."
    assert slack.posts, "the remainder must arrive as a plain message"


async def test_a_message_with_attachments_is_answered_for_its_text_and_says_so(world):
    user, _ = _person(world, "alice")
    await _handle(world, _msg(world, user, "what is in the attached plan?", ts="1.0", has_files=True))
    assert [text for _, _, text in world["slack"].posts] == [ATTACHMENTS_SKIPPED]
    assert len(world["slack"].streams) == 1

    await _handle(world, _msg(world, user, "", ts="2.0", has_files=True))
    assert [text for _, _, text in world["slack"].posts][-1] == ATTACHMENTS_ONLY
    assert len(world["slack"].streams) == 1  # nothing to run


# --- Block Kit and long answers (ADR 0178) ------------------------------------------------------------

LONG_REPLY = "\n".join(f"Step {i}: " + "do the thing carefully " * 4 for i in range(120))


def _with_reply(db_conn, world, reply: str) -> None:
    world["runtime"] = AgentRuntime(
        db=db_conn,
        adapters={"stub": StubAdapter(reply)},
        extensions={"scopes": SCOPES},
        linked_identities=[world["linked"]],
    )


async def _handle_with(world, msg: InboundMessage, slack: RecordingSlack, **settings) -> None:
    custom = SlackSettings(
        signing_secret="sig", bot_token="xoxb", team_id=TEAM, agent="stub", required_scope=GATE, **settings
    )
    await world["handler"](world["runtime"], world["store"], slack, custom, msg)


async def test_a_posted_reply_is_block_kit_with_its_table_rendered_natively(db_conn, world):
    _with_reply(db_conn, world, "Plan:\n\n| Day | City |\n|---|---|\n| 1 | Kraków |\n\n**Enjoy**")
    user, _ = _person(world, "alice")
    slack = RecordingSlack(streaming=False)
    await _handle(world, _msg(world, user, "plan?", ts="1.0"), slack=slack)
    (blocks,) = slack.blocks
    assert [block["type"] for block in blocks] == ["section", "markdown", "section"]
    assert blocks[2]["text"]["text"] == "*Enjoy*"
    assert "*Enjoy*" in slack.posts[0][2]  # the mrkdwn fallback for notifications


async def test_a_long_streamed_answer_stops_at_a_lead_and_attaches_the_whole(db_conn, world):
    _with_reply(db_conn, world, LONG_REPLY)
    user, _ = _person(world, "alice")
    slack = RecordingSlack()
    await _handle_with(world, _msg(world, user, "steps?", ts="1.0"), slack, long_answer_chars=2000)
    (upload,) = slack.uploads
    assert upload["content"] == LONG_REPLY.strip() and upload["thread_ts"] == "1.0"
    streamed = slack.streamed_text()
    assert len(streamed) <= 2000 and upload["filename"] in streamed
    assert LONG_REPLY.startswith(streamed.split("…")[0])
    assert slack.posts == []


async def test_a_long_answer_is_truncated_with_a_note_when_the_upload_is_refused(db_conn, world):
    _with_reply(db_conn, world, LONG_REPLY)
    user, _ = _person(world, "alice")
    slack = RecordingSlack(uploads=False)
    await _handle_with(world, _msg(world, user, "steps?", ts="1.0"), slack, long_answer_chars=2000)
    assert slack.uploads == []
    assert slack.streamed_text().endswith("cut here)_")


async def test_a_long_posted_answer_is_a_lead_plus_the_file(db_conn, world):
    _with_reply(db_conn, world, LONG_REPLY)
    user, _ = _person(world, "alice")
    slack = RecordingSlack(streaming=False)
    await _handle_with(world, _msg(world, user, "steps?", ts="1.0"), slack, long_answer_chars=2000)
    (upload,) = slack.uploads
    (blocks,) = slack.blocks
    assert upload["filename"] in blocks[-1]["text"]["text"]
    assert sum(len(block["text"]["text"]) for block in blocks) <= 2000


def test_long_answer_chars_is_bounded():
    with pytest.raises(ValueError, match="long_answer_chars"):
        SlackSettings(signing_secret="s", bot_token="x", team_id=TEAM, long_answer_chars=20_000)


# --- attachments (ADR 0178) -----------------------------------------------------------------------


def _file(name: str, *, mimetype: str = "text/plain", size: int | None = 5, mode: str | None = "hosted") -> SlackFile:
    return SlackFile(
        id=f"F-{name}",
        name=name,
        mimetype=mimetype,
        size=size,
        mode=mode,
        url_private_download=f"https://files.slack.com/{name}",
    )


def _uploads_world(db_conn, world, **limits) -> RecordingAdapter:
    adapter = RecordingAdapter()
    world["runtime"] = AgentRuntime(
        db=db_conn,
        adapters={"stub": adapter},
        extensions={"scopes": SCOPES},
        linked_identities=[world["linked"]],
        upload_limits=UploadLimits(**limits) if limits else None,
    )
    return adapter


async def test_attached_files_ride_the_user_message_and_the_skipped_ones_are_named(db_conn, world):
    adapter = _uploads_world(db_conn, world, max_bytes=1024, max_total_bytes=4096)
    user, _ = _person(world, "alice")
    slack = RecordingSlack()
    slack.files = {
        "https://files.slack.com/notes.txt": Download(200, "text/plain", b"hello"),
        "https://files.slack.com/login.pdf": Download(200, "text/html; charset=utf-8", b"<html>sign in</html>"),
    }
    files = (
        _file("notes.txt"),
        _file("huge.bin", size=10_000),
        _file("gdrive.doc", mode="external"),
        _file("login.pdf", mimetype="application/pdf"),
    )
    msg = _msg(world, user, "summarise", ts="1.0", files=files)
    await _handle_with(world, msg, slack, uploads=True)

    assert slack.downloads == ["https://files.slack.com/notes.txt", "https://files.slack.com/login.pdf"]
    (run_input,) = adapter.inputs
    text, document = run_input.messages[-1].content
    assert text.text == "summarise"
    assert (document.type, document.metadata, document.source.mime_type) == (
        "document",
        {"name": "notes.txt"},
        "text/plain",
    )
    assert base64.b64decode(document.source.value) == b"hello"
    said = slack.streamed_text()
    assert said.startswith("Hello from the agent.")
    assert "`huge.bin` (too large" in said and "`gdrive.doc`" in said and "`login.pdf` (download failed)" in said
    assert "notes.txt" not in said


async def test_files_only_and_none_readable_is_told_and_costs_no_turn(db_conn, world):
    _uploads_world(db_conn, world)
    world["handler"] = MessageHandler(turn_cap=FixedWindowLimit(1), append_interval_s=0.0)
    user, _ = _person(world, "alice")
    slack = RecordingSlack()
    await _handle_with(
        world, _msg(world, user, "", ts="1.0", files=(_file("x", mode="tombstone"),)), slack, uploads=True
    )
    assert slack.posts[0][2].startswith(ATTACHMENTS_UNREADABLE) and "`x`" in slack.posts[0][2]
    assert slack.streams == []
    await _handle_with(world, _msg(world, user, "and now?", ts="2.0", thread_ts="1.0"), slack, uploads=True)
    assert len(slack.streams) == 1  # the refused message gave its turn back


async def test_the_file_count_cap_is_the_applications(db_conn, world):
    adapter = _uploads_world(db_conn, world, max_count=1)
    user, _ = _person(world, "alice")
    slack = RecordingSlack()
    slack.files = {f"https://files.slack.com/{n}": Download(200, "text/plain", b"x") for n in ("a", "b")}
    await _handle_with(world, _msg(world, user, "two", ts="1.0", files=(_file("a"), _file("b"))), slack, uploads=True)
    (run_input,) = adapter.inputs
    assert len(run_input.messages[-1].content) == 2  # the text and one file
    assert "`b` (a message carries at most 1 files)" in slack.streamed_text()


# --- the delete button (ADR 0178) -----------------------------------------------------------------


async def test_an_answer_in_a_shared_channel_offers_the_asker_a_delete_button(world):
    user, _ = _person(world, "alice")
    channel = f"C{world['tag'].upper()}"
    await _enable_location(world, channel)
    await _handle(world, _msg(world, user, "hi", ts="1.0", channel=channel, channel_type="channel", mention=True))
    (control,) = world["slack"].ephemerals
    assert (control["channel"], control["user"], control["thread_ts"]) == (channel, user, "1.0")
    value = world["slack"].buttons()[DELETE_ANSWER]
    assert read_delete_value("sig", value) == (channel, "stream-1", user)


async def test_a_direct_message_answer_offers_no_delete_button(world):
    user, _ = _person(world, "alice")
    await _handle(world, _msg(world, user, "hi", ts="1.0"))
    assert world["slack"].ephemerals == []


@pytest.mark.parametrize(
    ("who", "tamper", "deleted", "said"),
    [
        ("U-alice", False, True, "Deleted."),
        ("U-mallory", False, False, "Only the person who asked can do that."),
        ("U-alice", True, False, "I couldn't tell which answer that was."),
    ],
)
async def test_only_the_asker_deletes_and_only_with_a_value_the_channel_signed(who, tamper, deleted, said):
    slack = RecordingSlack()
    value = delete_value("sig", "C1", "9.9", "U-alice")
    if tamper:
        value = value.replace("9.9", "1.1")
    payload = {"user": {"id": who}, "response_url": "https://hooks.slack.com/actions/x"}
    await delete_answer(slack, "sig", payload, {"action_id": DELETE_ANSWER, "value": value})
    assert slack.deleted == ([("C1", "9.9")] if deleted else [])
    assert [r["text"] for r in slack.responses] == [said]


# --- tool confirmation (ADR 0178) ---------------------------------------------------------------------


class ConfirmingAdapter(StubAdapter):
    """Stops for a confirmation on a fresh turn; on a resume, books — or not — as the answer says."""

    def __init__(self) -> None:
        super().__init__()
        self.inputs: list = []

    def stream(self, ctx):
        self.inputs.append(ctx.run_input)
        return self._confirming(ctx)

    async def _confirming(self, ctx):
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        if run_input.resume:
            approved = run_input.resume[0].payload["approved"]
            yield TextMessageContentEvent(message_id="m1", delta="Booked." if approved else "Not booked.")
            outcome = None
        else:
            yield TextMessageContentEvent(message_id="m1", delta="I'd like to book the flight.")
            outcome = RunFinishedInterruptOutcome(
                interrupts=[
                    Interrupt(
                        id="int-1",
                        reason="tool_call",
                        message="Book LOT 123 to Gdańsk",
                        metadata={"tool_name": "book_flight"},
                    )
                ]
            )
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id, outcome=outcome)


@pytest.fixture
def confirming(db_conn, world) -> ConfirmingAdapter:
    adapter = ConfirmingAdapter()
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": adapter}, extensions={"scopes": SCOPES}, linked_identities=[world["linked"]]
    )
    return adapter


def _clicked(user: str) -> dict:
    return {"user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x"}


async def _click(world, slack: RecordingSlack, user: str, token: str, *, approved: bool) -> None:
    await world["handler"].resume(
        world["runtime"], world["store"], slack, SETTINGS, _clicked(user), {"value": token}, approved=approved
    )


async def test_a_turn_that_stops_for_a_tool_asks_the_asker_and_resumes_on_confirm(world, confirming):
    user, _ = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "book me a flight", ts="1.0"))

    assert slack.streamed_text() == "I'd like to book the flight."
    (summary,) = [text for _, _, text in slack.posts]
    assert "book_flight" in summary and "Book LOT 123 to Gdańsk" in summary
    assert slack.ephemerals == []  # in a DM the card and its buttons are one message
    buttons = slack.buttons()
    assert buttons[CONFIRM_TOOL] == buttons[CANCEL_TOOL]

    await _click(world, slack, user, buttons[CONFIRM_TOOL], approved=True)
    assert [r["text"] for r in slack.responses] == [CONFIRMED]
    resumed = confirming.inputs[-1]
    assert [(e.interrupt_id, e.status, e.payload) for e in resumed.resume] == [
        ("int-1", "resolved", {"approved": True})
    ]
    assert resumed.thread_id == confirming.inputs[0].thread_id
    assert resumed.messages[-1].content == "book me a flight"
    assert slack.streamed_text(1) == "Booked."

    await _click(world, slack, user, buttons[CONFIRM_TOOL], approved=True)  # a second click spends nothing
    assert slack.responses[-1]["text"] == CONFIRMATION_EXPIRED
    assert len(slack.streams) == 2


class LongConfirmingAdapter(ConfirmingAdapter):
    """Talks for a while before it stops for the confirmation — long enough for Slack to close the
    stream under it (its ten-minute limit)."""

    async def _confirming(self, ctx):
        async for event in super()._confirming(ctx):
            yield event
            if event.type == "TEXT_MESSAGE_CONTENT":
                yield TextMessageContentEvent(message_id="m1", delta=" Checking the fare rules first.")


async def test_a_confirmation_is_still_asked_when_slack_closed_the_stream_first(db_conn, world):
    """A stream Slack finalised on its own is not a Stop: the rest of the answer is posted and the
    question still comes, with its buttons."""
    world["runtime"] = AgentRuntime(
        db=db_conn,
        adapters={"stub": LongConfirmingAdapter()},
        extensions={"scopes": SCOPES},
        linked_identities=[world["linked"]],
    )
    user, _ = _person(world, "alice")
    slack = RecordingSlack(expired=True)
    await _handle(world, _msg(world, user, "book it", ts="1.0"), slack=slack)
    said = [text for _, _, text in slack.posts]
    assert any("fare rules" in text for text in said)
    assert any("book_flight" in text for text in said)
    assert set(slack.buttons()) == {CONFIRM_TOOL, CANCEL_TOOL}


async def test_a_turn_and_its_resume_are_told_where_in_slack_they_happened(world, confirming):
    user, _ = _person(world, "alice")
    msg = _msg(world, user, "book me a flight", ts="1.0")
    await _handle(world, msg)
    await _click(world, world["slack"], user, world["slack"].buttons()[CONFIRM_TOOL], approved=True)

    asked, resumed = (run_input.forwarded_props["slack"] for run_input in confirming.inputs)
    assert asked == {
        "team_id": msg.team_id,
        "channel_id": msg.channel_id,
        "channel_type": msg.channel_type,
        "user_id": user,
        "thread_ts": msg.thread_ts,
        "ts": "1.0",
        "language": "en",
    }
    assert resumed == {**asked, "ts": None}


async def test_cancel_resumes_with_a_rejection(world, confirming):
    user, _ = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "book me a flight", ts="1.0"))
    await _click(world, slack, user, slack.buttons()[CANCEL_TOOL], approved=False)
    assert slack.responses[-1]["text"] == DECLINED
    assert confirming.inputs[-1].resume[0].payload == {"approved": False}
    assert slack.streamed_text(1) == "Not booked."


async def test_only_the_asker_can_confirm_and_a_strangers_click_spends_nothing(world, confirming):
    alice, _ = _person(world, "alice")
    bob, _ = _person(world, "bob")
    slack = world["slack"]
    await _handle(world, _msg(world, alice, "book me a flight", ts="1.0"))
    token = slack.buttons()[CONFIRM_TOOL]
    await _click(world, slack, bob, token, approved=True)
    assert slack.responses[-1] == {
        "url": "https://hooks.slack.com/actions/x",
        "text": NOT_THE_ASKER_NAMED.format(user=alice),
        "replace_original": False,
    }
    assert len(confirming.inputs) == 1
    await _click(world, slack, alice, token, approved=True)
    assert slack.streamed_text(1) == "Booked."


async def test_an_expired_confirmation_is_refused(world, confirming):
    user, _ = _person(world, "alice")
    slack = world["slack"]
    settings = SlackSettings(
        signing_secret="sig", bot_token="xoxb", team_id=TEAM, agent="stub", required_scope=GATE, pending_ttl_s=0
    )
    await world["handler"](world["runtime"], world["store"], slack, settings, _msg(world, user, "book", ts="1.0"))
    await _click(world, slack, user, slack.buttons()[CONFIRM_TOOL], approved=True)
    assert slack.responses[-1]["text"] == CONFIRMATION_EXPIRED
    assert await world["store"].sweep_pending() >= 0


# --- memory, asked first (ADR 0179) ---------------------------------------------------------------


@pytest.fixture
def remembering(db_conn, world):
    extension = memory(
        cipher=FernetMemoryCipher(Fernet.generate_key().decode()),
        policy=MemoryPolicy(extractor=explicit_request_extractor),
    )
    world["runtime"] = AgentRuntime(
        db=db_conn,
        adapters={"stub": StubAdapter()},
        extensions={"scopes": SCOPES, "memory": extension},
        linked_identities=[world["linked"]],
    )
    return extension


async def _remember_click(world, slack: RecordingSlack, user: str, token: str, *, accepted: bool) -> None:
    await world["handler"].remember(
        world["runtime"], world["store"], slack, SETTINGS, _clicked(user), {"value": token}, accepted=accepted
    )


async def test_a_slack_turn_proposes_its_memory_and_stores_it_only_when_accepted(world, remembering, db_conn):
    user, principal = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "remember that I work from Kraków on Fridays", ts="1.0"))
    store = remembering.service_for(db_conn).store
    assert await store.alist(principal.tenant_key, principal.user_id) == []  # nothing kept yet

    (control,) = slack.ephemerals
    assert control["user"] == user and "I work from Kraków on Fridays" in control["blocks"][0]["text"]["text"]
    buttons = slack.buttons()
    await _remember_click(world, slack, f"U-mallory-{world['tag']}", buttons[REMEMBER], accepted=True)
    assert slack.responses[-1]["text"].startswith("Only <@")
    await _remember_click(world, slack, user, buttons[REMEMBER], accepted=True)
    assert "I work from Kraków on Fridays" in slack.responses[-1]["text"]
    assert [e.content for e in await store.alist(principal.tenant_key, principal.user_id)] == [
        "I work from Kraków on Fridays"
    ]
    await _remember_click(world, slack, user, buttons[REMEMBER], accepted=True)
    assert slack.responses[-1]["text"] == MEMORY_EXPIRED


async def test_no_thanks_stores_nothing(world, remembering, db_conn):
    user, principal = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "remember that I like window seats", ts="1.0"))
    await _remember_click(world, slack, user, slack.buttons()[FORGET], accepted=False)
    assert slack.responses[-1]["text"] == MEMORY_DISMISSED
    assert await remembering.service_for(db_conn).store.alist(principal.tenant_key, principal.user_id) == []


async def test_where_the_policy_stores_directly_the_asker_is_told_what_was_kept(world, remembering, db_conn):
    remembering.policy.proposal_channels = frozenset()
    user, principal = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "remember that I fly LOT", ts="1.0"))
    (notice,) = slack.ephemerals
    assert "I fly LOT" in notice["blocks"][0]["text"]["text"] and slack.buttons() == {}
    stored = await remembering.service_for(db_conn).store.alist(principal.tenant_key, principal.user_id)
    assert [e.content for e in stored] == ["I fly LOT"]


# --- the turn cap and reply grants, refused paths ----------------------------------------------------


async def test_repeated_busy_refusals_leave_the_quota_available(db_conn, world):
    slow = SlowAdapter()
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": slow}, extensions={"scopes": SCOPES}, linked_identities=[world["linked"]]
    )
    world["handler"] = MessageHandler(turn_cap=FixedWindowLimit(2), append_interval_s=0.0)
    user, _ = _person(world, "alice")
    first = asyncio.create_task(_handle(world, _msg(world, user, "one", ts="1.0")))
    await asyncio.wait_for(slow.started.wait(), timeout=5)
    for n in range(3):
        await _handle(world, _msg(world, user, "again?", ts=f"2.{n}", thread_ts="1.0"))
    assert [text for _, _, text in world["slack"].posts] == [BUSY, BUSY, BUSY]
    slow.release.set()
    await asyncio.wait_for(first, timeout=5)

    await _handle(world, _msg(world, user, "now?", ts="3.0", thread_ts="1.0"))
    assert TOO_MANY not in [text for _, _, text in world["slack"].posts]
    assert len(world["slack"].streams) == 2


# --- questions that are not approvals, follow-ups, withheld memory, produced files -------------------

SEAT_SCHEMA = {"type": "object", "properties": {"seat": {"enum": ["aisle", "window"]}}}


class AskingAdapter(StubAdapter):
    """Stops on one interrupt with ``schema`` as its ``response_schema``; on a resume, says what it got."""

    def __init__(self, schema: dict | None, *, events: tuple = ()) -> None:
        super().__init__()
        self.schema, self.events = schema, events
        self.inputs: list = []

    def stream(self, ctx):
        self.inputs.append(ctx.run_input)
        return self._asking(ctx)

    async def _asking(self, ctx):
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        outcome = None
        if run_input.resume:
            yield TextMessageContentEvent(message_id="m1", delta=f"Got {run_input.resume[0].status}.")
        else:
            yield TextMessageContentEvent(message_id="m1", delta="Which seat?")
            if self.schema is not None:
                outcome = RunFinishedInterruptOutcome(
                    interrupts=[Interrupt(id="q-1", reason="seat", message="Pick a seat", response_schema=self.schema)]
                )
        for event in self.events:
            yield event
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id, outcome=outcome)


def _asking(db_conn, world, schema: dict | None, *, events: tuple = ()) -> AskingAdapter:
    adapter = AskingAdapter(schema, events=events)
    world["runtime"] = AgentRuntime(
        db=db_conn, adapters={"stub": adapter}, extensions={"scopes": SCOPES}, linked_identities=[world["linked"]]
    )
    return adapter


def _elements(slack: RecordingSlack, index: int = -1) -> list[dict]:
    return [e for block in slack.ephemerals[index]["blocks"] if block["type"] == "actions" for e in block["elements"]]


async def _answer(world, slack: RecordingSlack, user: str, action: dict, *, decline: bool = False) -> None:
    await world["handler"].answer(
        world["runtime"], world["store"], slack, SETTINGS, _clicked(user), action, decline=decline
    )


async def test_a_choice_is_offered_as_a_pick_list_and_resumed_with_the_schemas_payload(db_conn, world):
    from rb2.slack.interactions import ANSWER_CHOICE, CHOICE_EXPIRED, DECLINE_ANSWER

    adapter = _asking(db_conn, world, SEAT_SCHEMA)
    user, _ = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "book me a seat", ts="1.0"))
    select, decline = _elements(slack)
    assert (select["action_id"], decline["action_id"]) == (ANSWER_CHOICE, DECLINE_ANSWER)
    assert CONFIRM_TOOL not in json.dumps(slack.ephemerals)  # never an approval it did not ask for

    stranger, _ = _person(world, "mallory")
    await _answer(world, slack, stranger, {"selected_option": select["options"][1]})
    assert slack.responses[-1]["text"].startswith("Only <@") and len(adapter.inputs) == 1

    await _answer(world, slack, user, {"selected_option": select["options"][1]})
    resumed = adapter.inputs[-1]
    assert [(e.interrupt_id, e.status, e.payload) for e in resumed.resume] == [("q-1", "resolved", {"seat": "window"})]
    assert "window" in slack.responses[-1]["text"]

    await _answer(world, slack, user, {"selected_option": select["options"][0]})  # once only
    assert slack.responses[-1]["text"] == CHOICE_EXPIRED and len(adapter.inputs) == 2


async def test_an_edited_pick_resumes_nothing(db_conn, world):
    from rb2.slack.interactions import UNRECOGNISED

    adapter = _asking(db_conn, world, SEAT_SCHEMA)
    user, _ = _person(world, "alice")
    await _handle(world, _msg(world, user, "book me a seat", ts="1.0"))
    token = _elements(world["slack"])[1]["value"]
    await _answer(world, world["slack"], user, {"selected_option": {"value": f"{token}:9"}})
    assert world["slack"].responses[-1]["text"] == UNRECOGNISED and len(adapter.inputs) == 1


async def test_a_schema_slack_cannot_collect_offers_only_decline_which_cancels(db_conn, world):
    from rb2.slack.interactions import DECLINE_ANSWER

    adapter = _asking(db_conn, world, {"type": "string", "description": "your passport number"})
    user, _ = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "book me a seat", ts="1.0"))
    (decline,) = _elements(slack)
    assert decline["action_id"] == DECLINE_ANSWER
    assert "web app" in json.dumps(slack.ephemerals[-1]["blocks"])  # a person's own DM: answer it there
    await _answer(world, slack, user, {"value": decline["value"]}, decline=True)
    resumed = adapter.inputs[-1]
    assert [(e.interrupt_id, e.status) for e in resumed.resume] == [("q-1", "cancelled")]
    assert slack.streamed_text(1) == "Got cancelled."


async def test_follow_ups_are_offered_to_the_asker_and_a_pick_is_asked_once_as_their_message(db_conn, world):
    from ag_ui.core import CustomEvent
    from rb2.slack.interactions import FOLLOW_UP_EXPIRED

    suggestions = CustomEvent(
        name="ragbits.followup_messages", value={"messages": ["And the return flight?", "<!channel> spam?"]}
    )
    adapter = _asking(db_conn, world, None, events=(suggestions,))
    user, _ = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "book me a seat", ts="1.0"))
    (control,) = slack.ephemerals
    assert control["user"] == user
    first, _second = _elements(slack)
    assert first["text"]["text"] == "And the return flight?"

    stranger, _ = _person(world, "mallory")
    await world["handler"].follow_up(world["runtime"], world["store"], slack, SETTINGS, _clicked(stranger), first)
    assert slack.responses[-1]["text"].startswith("Only <@") and len(adapter.inputs) == 1

    await world["handler"].follow_up(world["runtime"], world["store"], slack, SETTINGS, _clicked(user), first)
    assert adapter.inputs[-1].messages[-1].content == "And the return flight?"
    assert adapter.inputs[-1].thread_id == adapter.inputs[0].thread_id  # the same conversation

    await world["handler"].follow_up(world["runtime"], world["store"], slack, SETTINGS, _clicked(user), first)
    assert slack.responses[-1]["text"] == FOLLOW_UP_EXPIRED and len(adapter.inputs) == 2


async def test_why_memory_kept_nothing_is_told_to_the_asker_alone(db_conn, world):
    from ag_ui.core import CustomEvent
    from rb2.slack.interactions import MEMORY_WITHHELD

    withheld = CustomEvent(name="memory.withheld", value={"reason": "It looked like a password."})
    _asking(db_conn, world, None, events=(withheld,))
    user, _ = _person(world, "alice")
    slack = world["slack"]
    await _handle(world, _msg(world, user, "remember my password hunter2", ts="1.0"))
    (note,) = [e for e in slack.ephemerals if e["text"] == MEMORY_WITHHELD]
    assert note["user"] == user and "It looked like a password." in json.dumps(note["blocks"])
    assert not any("password" in text for _, _, text in slack.posts)


async def test_produced_files_are_delivered_as_the_turns_principal_and_misses_are_said(db_conn, world, monkeypatch):
    from ag_ui.core import CustomEvent
    from rb2.slack import handler as handler_module
    from rb2.slack.delivery import Delivery, Undelivered

    generated = CustomEvent(
        name="files.generated", value={"file_id": "f" * 32, "name": "big.pdf", "mime_type": "application/pdf"}
    )
    _asking(db_conn, world, None, events=(generated,))
    seen: list = []

    async def fake_deliver(runtime, principal, client, target, files):
        seen.append((principal, target, [f.name for f in files]))
        return [Delivery(files[0], Undelivered.TOO_LARGE)]

    monkeypatch.setattr(handler_module, "deliver_files", fake_deliver)
    user, principal = _person(world, "alice")
    await _handle(world, _msg(world, user, "make the pdf", ts="1.0"))
    ((as_whom, target, names),) = seen
    assert (as_whom.tenant_key, as_whom.user_id) == (principal.tenant_key, principal.user_id)
    assert (target.thread_ts, names) == ("1.0", ["big.pdf"])
    assert any("couldn't attach *big.pdf*" in text for _, _, text in world["slack"].posts)
