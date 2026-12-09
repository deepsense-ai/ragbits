"""The Slack renderer on its own: typed AG-UI events in, the Slack calls it makes out.

What is pinned: text streams as before and falls back to Block Kit; where the client streams chunks,
tool calls and subagents are Slack task cards beside the text — a task's title and status, never a
tool's arguments or result, and its details only in a person's own DM; a stream refused in chunks
mode falls back to plain Markdown; a connection the turn needs is told as *connect it* in a DM and
as *an administrator adds it* in a shared space, with no link there; a produced file is named and
never linked; Slack's stop, the channel's stop, a shutdown and a delivery failure all end the
turn without leaving anything spinning; broadcast mentions never reach Slack.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from ag_ui.core import (
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    CustomEvent,
    Interrupt,
    MessagesSnapshotEvent,
    RawEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from rb2.slack.client import SlackApiUnsupported, SlackCallFailed, StreamNotOpen
from rb2.slack.long_answer import TRUNCATED_NOTE
from rb2.slack.renderer import (
    INTERRUPTED_NOTE,
    NO_REPLY,
    PLAN_WORKING,
    STOPPED_NOTE,
    Audience,
    ReplyTarget,
    SlackRenderer,
    WebChunkStream,
    plan_done,
)
from slack_sdk.errors import SlackApiError

TARGET = ReplyTarget(team_id="T1", channel_id="C1", thread_ts="1.0", user_id="U1")
PROJECT = "https://agent.example/"
SECRET = "sk-live-do-not-show"

# --- fakes ----------------------------------------------------------------------------------------


class FakeSlack:
    """Records every call; streams Markdown, and — with ``chunks`` — chunks too."""

    def __init__(self, *, stream: bool = True, uploads: bool = True, posts: bool = True) -> None:
        self.stream, self.uploads_work, self.posts_work = stream, uploads, posts
        self.calls: list[tuple[str, dict]] = []
        self.fail_on: dict[str, Exception] = {}

    def _record(self, name: str, **kwargs) -> None:
        self.calls.append((name, kwargs))
        if name in self.fail_on:
            raise self.fail_on.pop(name)

    def named(self, name: str) -> list[dict]:
        return [kwargs for call, kwargs in self.calls if call == name]

    def everything(self) -> str:
        return json.dumps(self.calls, default=str, ensure_ascii=False)

    async def post_message(self, *, channel, thread_ts, text, blocks=None):
        self._record("post_message", channel=channel, thread_ts=thread_ts, text=text, blocks=blocks)
        if not self.posts_work:
            raise RuntimeError("channel_not_found")
        return f"post-{len(self.named('post_message'))}"

    async def upload_file(self, *, channel, thread_ts, content, filename, title):
        self._record("upload_file", channel=channel, thread_ts=thread_ts, content=content, filename=filename)
        if not self.uploads_work:
            raise RuntimeError("missing_scope")

    async def start_stream(self, *, channel, thread_ts, recipient_team_id, recipient_user_id, text):
        self._record("start_stream", channel=channel, text=text, recipient=(recipient_team_id, recipient_user_id))
        if not self.stream:
            raise SlackApiUnsupported("unknown_method")
        return "stream-1"

    async def append_stream(self, *, channel, ts, text):
        self._record("append_stream", ts=ts, text=text)

    async def stop_stream(self, *, channel, ts, text):
        self._record("stop_stream", ts=ts, text=text)

    async def set_status(self, *, channel, thread_ts, status):
        self._record("set_status", status=status)

    def streamed(self) -> str:
        parts = [c["text"] for c in self.named("start_stream")]
        parts += [kwargs["text"] for call, kwargs in self.calls if call in ("append_stream", "stop_stream")]
        return "".join(parts)


class ChunkSlack(FakeSlack):
    """A client that also streams chunks (``ChunkStream``)."""

    def __init__(self, *, chunks: bool = True, **kwargs) -> None:
        super().__init__(**kwargs)
        self.chunks_work = chunks

    async def start_chunk_stream(self, *, channel, thread_ts, recipient_team_id, recipient_user_id, chunks):
        self._record("start_chunks", chunks=chunks, recipient=(recipient_team_id, recipient_user_id))
        if not self.chunks_work:
            raise SlackApiUnsupported("invalid_chunks")
        return "chunks-1"

    async def append_chunks(self, *, channel, ts, chunks):
        self._record("append_chunks", chunks=chunks)

    async def stop_chunk_stream(self, *, channel, ts, chunks):
        self._record("stop_chunks", chunks=chunks)

    def all_chunks(self) -> list[dict]:
        return [chunk for call, kwargs in self.calls if call.endswith("chunks") for chunk in kwargs["chunks"]]

    def chunk_text(self) -> str:
        return "".join(c["text"] for c in self.all_chunks() if c["type"] == "markdown_text")

    def tasks(self, task_id: str) -> list[dict]:
        return [c for c in self.all_chunks() if c["type"] == "task_update" and c["id"] == task_id]

    def shown(self, task_id: str, field: str) -> str:
        """A card's ``details`` or ``output`` as Slack shows it: each update's is added to the last."""
        return "".join(c.get(field, "") for c in self.tasks(task_id))

    def footer_text(self) -> str:
        blocks = [b for c in self.all_chunks() if c["type"] == "blocks" for b in c["blocks"]]
        return json.dumps(blocks, ensure_ascii=False)


class FakeTurn:
    """A turn handle over a fixed list of events; ``hold`` keeps it open until cancelled."""

    conversation_id = "conv-1"

    def __init__(self, events: list, *, hold: bool = False) -> None:
        self.events, self.hold = events, hold
        self.cancelled = 0
        self._released = asyncio.Event()

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for event in self.events:
            yield event
        if self.hold:
            await self._released.wait()

    def cancel(self) -> None:
        self.cancelled += 1
        self._released.set()


def text(*parts: str, message_id: str = "m1") -> list:
    return [
        TextMessageStartEvent(message_id=message_id, role="assistant"),
        *(TextMessageContentEvent(message_id=message_id, delta=p) for p in parts),
        TextMessageEndEvent(message_id=message_id),
    ]


def tool(call_id: str = "t1", name: str = "lookup") -> list:
    return [
        ToolCallStartEvent(tool_call_id=call_id, tool_call_name=name),
        ToolCallArgsEvent(tool_call_id=call_id, delta=json.dumps({"api_key": SECRET})),
        ToolCallEndEvent(tool_call_id=call_id),
        ToolCallResultEvent(message_id="r1", tool_call_id=call_id, content=f"result with {SECRET}"),
    ]


START = RunStartedEvent(thread_id="conv-1", run_id="r")
FINISH = RunFinishedEvent(thread_id="conv-1", run_id="r")


async def render(slack, events, **kwargs) -> SlackRenderer:
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0, **kwargs)
    turn = FakeTurn([START, *events, FINISH])
    await renderer.render(turn)
    assert turn.cancelled, "the turn handle is always cancelled on the way out"
    return renderer


# --- text, as before ------------------------------------------------------------------------------


async def test_a_plain_client_streams_markdown_and_shows_tools_on_the_status_line():
    slack = FakeSlack()
    await render(slack, [*text("Hello "), *tool(), *text("world", message_id="m1")])
    assert slack.streamed() == "Hello world"
    statuses = [c["status"] for c in slack.named("set_status")]
    assert statuses[0] == "is thinking…" and "is using lookup…" in statuses and statuses[-1] == ""
    assert SECRET not in slack.everything()


async def test_where_slack_does_not_stream_the_reply_is_block_kit():
    slack = FakeSlack(stream=False)
    renderer = await render(slack, text("| a | b |\n|---|---|\n| 1 | 2 |"))
    (post,) = slack.named("post_message")
    assert [b["type"] for b in post["blocks"]] == ["markdown"]
    assert renderer.answer_ts == "post-1"


async def test_separate_assistant_messages_are_separate_paragraphs():
    slack = FakeSlack()
    await render(slack, [*text("I'll check."), *tool(), *text("Here it is.", message_id="m2")])
    assert slack.streamed() == "I'll check.\n\nHere it is."


async def test_what_is_not_the_answer_is_never_rendered():
    """Reasoning, state, snapshots and raw events are the web UI's or nobody's."""
    slack = ChunkSlack()
    await render(
        slack,
        [
            ReasoningMessageStartEvent(message_id="th", role="reasoning"),
            ReasoningMessageContentEvent(message_id="th", delta=f"private thought {SECRET}"),
            ReasoningMessageEndEvent(message_id="th"),
            StateSnapshotEvent(snapshot={"token": SECRET}),
            MessagesSnapshotEvent(messages=[]),
            RawEvent(event={"secret": SECRET}),
            CustomEvent(name="ragbits.usage", value={"secret": SECRET}),
            CustomEvent(name="some.extension.thing", value={"secret": SECRET}),
            *text("Answer."),
        ],
    )
    assert slack.chunk_text() == "Answer."
    assert SECRET not in slack.everything()


async def test_broadcast_mentions_never_reach_slack():
    slack = FakeSlack()
    await render(slack, text("Hey <!channel> and <!here|here>, ping <!subteam^S123|@oncall>."))
    assert slack.streamed() == "Hey @channel and @here, ping @oncall."
    posted = FakeSlack(stream=False)
    await render(posted, text("<!everyone> look"))
    assert "<!everyone>" not in posted.everything()


# --- task cards (chunks) --------------------------------------------------------------------------


async def test_a_tool_call_is_a_task_card_beside_the_text_without_its_arguments_or_result():
    slack = ChunkSlack()
    await render(slack, [*text("Let me look. "), *tool(), *text("Found it.", message_id="m1")])
    (start,) = slack.named("start_chunks")
    assert start["chunks"] == [{"type": "markdown_text", "text": "Let me look. "}]
    assert start["recipient"] == ("T1", "U1")
    statuses = [t["status"] for t in slack.tasks("t1")]
    assert statuses[0] == "in_progress" and statuses[-1] == "complete"
    assert {t["title"] for t in slack.tasks("t1")} == {"lookup"}
    assert slack.chunk_text() == "Let me look. Found it."
    assert SECRET not in slack.everything()
    assert slack.named("start_stream") == []  # one mode per stream


async def test_a_plan_titles_the_steps_while_working_and_counts_them_when_done():
    slack = ChunkSlack()
    await render(
        slack,
        [*tool("t1"), *tool("t2", name="search"), *text("Found it.")],
        task_display_mode="plan",
    )
    titles = [c["title"] for c in slack.all_chunks() if c["type"] == "plan_update"]
    assert titles == [PLAN_WORKING, plan_done(2)]
    assert slack.chunk_text() == "Found it."


async def test_repeated_calls_of_one_tool_are_one_counted_step():
    slack = ChunkSlack()
    await render(
        slack,
        [*tool("t1"), *tool("t2"), *tool("t3"), *tool("t4", name="search"), *text("Done.")],
        task_display_mode="plan",
    )
    ids = {c["id"] for c in slack.all_chunks() if c["type"] == "task_update"}
    assert ids == {"t1", "t4"}
    assert slack.tasks("t1")[-1]["title"] == "lookup ×3" and slack.tasks("t1")[-1]["status"] == "complete"
    titles = [c["title"] for c in slack.all_chunks() if c["type"] == "plan_update"]
    assert titles[-1] == plan_done(4)


async def test_a_counted_step_is_complete_only_once_every_call_has_finished():
    slack = ChunkSlack()
    first, second = tool("t1"), tool("t2")
    await render(slack, [first[0], second[0], *first[1:], *second[1:], *text("Done.")], task_display_mode="plan")
    statuses = [t["status"] for t in slack.tasks("t1")]
    assert statuses[-1] == "complete" and statuses[:-1] == ["in_progress"] * (len(statuses) - 1)


async def test_a_timeline_and_a_plan_without_steps_carry_no_plan_title():
    timeline, quiet = ChunkSlack(), ChunkSlack()
    await render(timeline, [*tool(), *text("Done.")])
    await render(quiet, text("Done."), task_display_mode="plan")
    for slack in (timeline, quiet):
        assert not [c for c in slack.all_chunks() if c["type"] == "plan_update"]


async def test_a_task_update_goes_out_at_once_with_the_text_before_it():
    """A tool can run for minutes: its card must not wait for the next text delta."""
    slack = ChunkSlack()
    renderer = SlackRenderer(slack, TARGET, append_interval_s=3600.0)
    turn = FakeTurn([START, *text("a", "b"), ToolCallStartEvent(tool_call_id="t1", tool_call_name="slow")], hold=True)
    task = asyncio.create_task(renderer.render(turn))
    for _ in range(50):
        await asyncio.sleep(0)
    append = slack.named("append_chunks")[-1]["chunks"]
    assert append[0] == {"type": "markdown_text", "text": "b"} and append[1]["status"] == "in_progress"
    renderer.stop()
    await asyncio.wait_for(task, timeout=5)


async def test_tool_display_names_the_task_and_marks_failure_and_shows_details_only_in_a_dm():
    display = CustomEvent(
        name="ragbits.tool_display",
        value={"toolCallId": "t1", "label": "Searching flights", "detail": "KRK → GDN", "failed": True},
    )
    events = [ToolCallStartEvent(tool_call_id="t1", tool_call_name="search"), display, *text("Sorry.")]
    shared = ChunkSlack()
    await render(shared, events)
    assert shared.tasks("t1")[-1]["title"] == "Searching flights"
    assert shared.tasks("t1")[-1]["status"] == "error"
    assert "KRK" not in shared.everything()
    personal = ChunkSlack()
    await render(personal, events, audience=Audience.PERSONAL)
    assert personal.tasks("t1")[-1]["details"] == "KRK → GDN"


async def test_a_card_says_each_line_of_details_once_since_slack_adds_every_update_to_it():
    def display(call: str, detail: str) -> CustomEvent:
        return CustomEvent(name="ragbits.tool_display", value={"toolCallId": call, "detail": detail})

    events = [
        ToolCallStartEvent(tool_call_id="t1", tool_call_name="search"),
        display("t1", "pre-sales"),
        ToolCallStartEvent(tool_call_id="t2", tool_call_name="search"),
        display("t2", "pre-sales"),
        display("t2", "delivery"),
        *text("Done."),
    ]
    slack = ChunkSlack()
    await render(slack, events, audience=Audience.PERSONAL)
    assert slack.tasks("t1")[-1]["title"] == "search ×2"
    assert slack.shown("t1", "details") == "pre-sales\ndelivery"


async def test_subagents_are_tasks_once_under_way_and_their_summaries_stay_in_a_dm():
    rows = [
        {"id": "a", "label": "Planner", "status": "in_progress", "summary": None, "detail": None},
        {"id": "b", "label": "Booker", "status": "pending", "summary": None, "detail": None},
    ]
    events = [
        ActivitySnapshotEvent(message_id="sub", activity_type="SUBAGENTS", content={"subagents": rows}),
        ActivityDeltaEvent(
            message_id="sub",
            activity_type="SUBAGENTS",
            patch=[
                {"op": "replace", "path": "/subagents/0/status", "value": "completed"},
                {"op": "replace", "path": "/subagents/0/summary", "value": "3 options"},
            ],
        ),
        ActivitySnapshotEvent(message_id="other", activity_type="SEARCH", content={"rows": [SECRET]}),
        *text("Done."),
    ]
    personal = ChunkSlack()
    await render(personal, events, audience=Audience.PERSONAL)
    assert [t["status"] for t in personal.tasks("sub:a")] == ["in_progress", "complete"]
    assert personal.tasks("sub:a")[-1]["output"] == "3 options"
    assert personal.tasks("sub:b") == []  # pending is not shown
    shared = ChunkSlack()
    await render(shared, events)
    assert "3 options" not in shared.everything() and SECRET not in shared.everything()


async def test_where_chunks_are_refused_the_reply_streams_plain_markdown():
    slack = ChunkSlack(chunks=False)
    await render(slack, [*text("Hi "), *tool(), *text("there")])
    assert slack.named("start_chunks")
    assert slack.streamed() == "Hi there"
    assert "is using lookup…" in [c["status"] for c in slack.named("set_status")]


async def test_a_turn_that_only_called_tools_still_says_it_ended():
    slack = ChunkSlack()
    await render(slack, tool())
    assert slack.chunk_text() == NO_REPLY
    assert slack.tasks("t1")[-1]["status"] == "complete"


async def test_web_chunk_stream_speaks_slacks_chunk_methods():
    class Web:
        def __init__(self) -> None:
            self.calls: list = []

        async def chat_startStream(self, **kwargs):
            self.calls.append(("start", kwargs))
            if kwargs["channel"] == "refused":
                raise SlackApiError("refused", {"ok": False, "error": "channel_type_not_supported"})
            return {"ts": "9.9"}

        async def chat_appendStream(self, **kwargs):
            self.calls.append(("append", kwargs))

        async def chat_stopStream(self, **kwargs):
            self.calls.append(("stop", kwargs))

    web = Web()
    stream = WebChunkStream(web)
    chunk = [{"type": "markdown_text", "text": "x"}]
    assert (
        await stream.start_chunk_stream(
            channel="C", thread_ts="1", recipient_team_id="T", recipient_user_id="U", chunks=chunk
        )
        == "9.9"
    )
    assert web.calls[0][1]["chunks"] == chunk and web.calls[0][1]["task_display_mode"] == "timeline"
    await stream.stop_chunk_stream(channel="C", ts="9.9", chunks=[])
    assert web.calls[-1][1]["chunks"] is None
    with pytest.raises(SlackApiUnsupported):
        await stream.start_chunk_stream(
            channel="refused", thread_ts="1", recipient_team_id="T", recipient_user_id="U", chunks=chunk
        )
    await WebChunkStream(web, "plan").start_chunk_stream(
        channel="C", thread_ts="1", recipient_team_id="T", recipient_user_id="U", chunks=chunk
    )
    assert web.calls[-1][1]["task_display_mode"] == "plan"


# --- connections, files, notices -------------------------------------------------------------------

NEEDED = CustomEvent(
    name="connections.required",
    value={"connection_id": "google", "display_name": "Google <!here>", "tool_name": "calendar"},
)


async def test_a_needed_connection_in_a_dm_says_where_to_connect_it():
    slack = ChunkSlack()
    renderer = await render(
        slack, [NEEDED, NEEDED, *text("I need Google.")], audience=Audience.PERSONAL, project_url=PROJECT
    )
    footer = slack.footer_text()
    assert footer.count("connect it") == 1  # once per connection
    assert f"<{PROJECT}?open=connections|" in footer and "&lt;!here&gt;" in footer
    assert [c.connection_id for c in renderer.connections_needed] == ["google"]


async def test_a_needed_connection_in_a_shared_space_asks_an_administrator_and_links_nothing():
    slack = ChunkSlack()
    await render(slack, [NEEDED, *text("I need Google.")], audience=Audience.SHARED, project_url=PROJECT)
    footer = slack.footer_text()
    assert "administrator" in footer
    assert PROJECT not in slack.everything() and "http" not in footer


async def test_a_plain_stream_carries_the_footer_as_markdown_and_a_post_as_blocks():
    plain = FakeSlack()
    await render(plain, [NEEDED, *text("Answer.")])
    assert plain.streamed().startswith("Answer.\n\n🔌") and "administrator" in plain.streamed()
    posted = FakeSlack(stream=False)
    await render(posted, [NEEDED, *text("Answer.")])
    (post,) = posted.named("post_message")
    assert post["blocks"][-1]["type"] == "context" and "administrator" in json.dumps(post["blocks"][-1])


async def test_a_produced_file_is_named_and_never_linked():
    generated = CustomEvent(
        name="files.generated",
        value={
            "file_id": "f" * 32,
            "name": "itinerary.pdf",
            "mime_type": "application/pdf",
            "download_url": "/api/files/ffff/download?sig=abc",
            "page_urls": ["/api/files/ffff/pages/1"],
        },
    )
    artifact = CustomEvent(
        name="ragbits.artifact", value={"id": "a1", "name": "chart.png", "mimeType": "image/png", "url": "/blobs/x"}
    )
    for audience in (Audience.PERSONAL, Audience.SHARED):
        slack = ChunkSlack()
        renderer = await render(slack, [generated, artifact, *text("Here.")], audience=audience, project_url=PROJECT)
        footer = slack.footer_text()
        assert "itinerary.pdf" in footer and "chart.png" in footer
        assert "/api/files" not in slack.everything() and "/blobs/" not in slack.everything()
        assert (PROJECT in footer) is (audience is Audience.PERSONAL)
        assert [f.name for f in renderer.files] == ["itinerary.pdf", "chart.png"]


async def test_the_runtime_saying_the_last_reply_was_not_saved_is_shown():
    slack = ChunkSlack()
    notice = CustomEvent(name="ragbits.turn_not_saved", value={"message": "Your previous reply wasn't saved."})
    await render(slack, [notice, *text("Hi.")])
    assert "Your previous reply wasn't saved." in slack.footer_text()


async def test_memory_outcomes_are_kept_for_the_handler_not_rendered():
    slack = ChunkSlack()
    renderer = await render(
        slack,
        [
            CustomEvent(name="memory.proposed", value={"candidates": [{"content": "likes trains"}]}),
            CustomEvent(name="memory.saved", value={"summary": "lives in Kraków"}),
            CustomEvent(name="memory.withheld", value={"reason": "looked like a password"}),
            *text("Ok."),
        ],
    )
    assert renderer.memory_proposals == [{"content": "likes trains"}]
    assert renderer.memories_saved == ["lives in Kraków"]
    assert renderer.memories_withheld == ["looked like a password"]
    assert "trains" not in slack.everything() and "password" not in slack.everything()


# --- interrupts, errors, stops, delivery ---------------------------------------------------------


async def test_an_interrupted_turn_keeps_its_interrupts_and_its_task_waits():
    slack = ChunkSlack()
    interrupt = Interrupt(
        id="i1",
        reason="tool_call",
        message="Book the flight",
        tool_call_id="t1",
        metadata={"tool_name": "book", "arguments": {"card": SECRET}},
    )
    stop = RunFinishedEvent(thread_id="conv-1", run_id="r", outcome=RunFinishedInterruptOutcome(interrupts=[interrupt]))
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    await renderer.render(FakeTurn([START, ToolCallStartEvent(tool_call_id="t1", tool_call_name="book"), stop]))
    assert [i.id for i in renderer.interrupts] == ["i1"]
    assert slack.tasks("t1")[-1] == {
        "type": "task_update",
        "id": "t1",
        "title": "book",
        "status": "complete",
        "output": "Waiting for confirmation",
    }
    assert NO_REPLY not in slack.everything() and SECRET not in slack.everything()


async def test_a_run_error_ends_the_reply_and_fails_running_tasks():
    slack = ChunkSlack()
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    events = [START, *text("Partial"), ToolCallStartEvent(tool_call_id="t1", tool_call_name="x")]
    await renderer.render(FakeTurn([*events, RunErrorEvent(message="the model timed out", code="internal_error")]))
    assert renderer.failed
    assert slack.chunk_text() == "Partial\n\nthe model timed out"
    assert slack.tasks("t1")[-1]["status"] == "error"


class CountingTurn(FakeTurn):
    """A turn that counts what the renderer actually read off it."""

    def __init__(self, events: list, **kwargs) -> None:
        super().__init__(events, **kwargs)
        self.read = 0

    async def _gen(self):
        for event in self.events:
            self.read += 1
            yield event
        if self.hold:
            await self._released.wait()


CLOSED = {
    "expired": StreamNotOpen("message_not_in_streaming_state"),
    "stopped in Slack": SlackApiError("stopped", {"ok": False, "error": "stopped_by_user"}),
}


@pytest.mark.parametrize("why", list(CLOSED))
async def test_a_stream_slack_closed_on_its_own_does_not_stop_the_turn_and_loses_nothing(why):
    """Slack's ten-minute limit, or a Stop the channel never accepted, finalises the *message* — the
    turn runs on and everything after the closed stream arrives as a posted message."""
    slack = ChunkSlack()
    slack.fail_on["append_chunks"] = CLOSED[why]
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    events = [START, *text("one ", "two ", "three"), FINISH]
    turn = CountingTurn(events)
    await renderer.render(turn)
    assert turn.read == len(events), "the renderer kept reading the turn"
    assert not renderer.stopped and not renderer.failed
    (post,) = slack.named("post_message")
    assert slack.chunk_text().startswith("one ") and "two three" in post["text"]
    assert slack.named("stop_chunks") == []  # nothing is sent to a stream Slack already ended


async def test_a_stop_the_channel_refused_leaves_the_requesters_turn_running():
    """Slack finalises the stream for whoever clicked; the registry says no; the turn goes on."""
    from rb2.slack.events import SlackUser, ThreadKey
    from rb2.slack.sessions import ActiveTurns, StopOutcome

    turns = ActiveTurns()
    thread = ThreadKey("T1", "C1", "1.0")
    slack = ChunkSlack()
    slack.fail_on["append_chunks"] = StreamNotOpen("message_not_in_streaming_state")
    async with turns.track(thread, SlackUser("T1", "U1"), slack) as active:
        active.shared = True
        renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
        events = [START, *text("first ", "second"), FINISH]
        turn = CountingTurn(events)
        active.on_stop(lambda: renderer.stop(finalized=active.finalized))
        active.bind(turn)
        outcome = turns.request_stop(thread, SlackUser("T1", "U2"), streaming_ts=("chunks-1",))
        await renderer.render(turn)
    assert outcome is StopOutcome.NOT_ALLOWED and not active.stopped
    assert turn.read == len(events) and not renderer.stopped
    assert "second" in slack.named("post_message")[0]["text"]


async def test_an_accepted_stop_on_a_stream_slack_ended_follows_it_with_the_note():
    slack = ChunkSlack()
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    turn = FakeTurn([START, *text("Working")], hold=True)
    task = asyncio.create_task(renderer.render(turn))
    for _ in range(50):
        await asyncio.sleep(0)
    renderer.stop(finalized=("chunks-1",))
    await asyncio.wait_for(task, timeout=5)
    assert renderer.stopped and turn.cancelled
    assert slack.named("stop_chunks") == []
    assert [post["text"] for post in slack.named("post_message")] == [STOPPED_NOTE]


async def test_a_stop_before_anything_was_said_posts_nothing():
    slack = ChunkSlack()
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    renderer.stop()
    await renderer.render(FakeTurn([START, *text("never")]))
    assert renderer.stopped and slack.calls == [c for c in slack.calls if c[0] == "set_status"]


@pytest.mark.parametrize("error", [StreamNotOpen("message_not_in_streaming_state"), RuntimeError("internal_error")])
async def test_a_failed_close_does_not_drop_the_tail(error):
    """The tail rides the close (text alone waits for the interval): a close Slack refuses — the
    stream expired, or anything else — posts it, with the notes under it."""
    slack = ChunkSlack()
    slack.fail_on["stop_chunks"] = error
    renderer = SlackRenderer(slack, TARGET, append_interval_s=3600.0)
    await renderer.render(FakeTurn([START, NEEDED, *text("Head. ", "and the tail."), FINISH]))
    (post,) = slack.named("post_message")
    assert post["text"].startswith("and the tail.")
    assert "administrator" in json.dumps(post["blocks"], ensure_ascii=False)  # the footer came along
    assert not renderer.stopped


async def test_a_failed_close_of_a_long_answer_still_says_where_the_rest_is():
    long = "\n".join(f"Step {i}: " + "do the thing carefully " * 4 for i in range(120))
    slack = ChunkSlack()
    slack.fail_on["stop_chunks"] = StreamNotOpen("message_not_in_streaming_state")
    await render(slack, text(long), long_answer_chars=2000)
    (upload,) = slack.named("upload_file")
    (post,) = slack.named("post_message")
    assert upload["filename"] in post["text"] and "Step 119" not in post["text"]


async def test_a_long_answer_whose_stream_slack_closed_mid_lead_is_still_attached_whole():
    long = "\n".join(f"Step {i}: " + "do the thing carefully " * 4 for i in range(120))
    slack = ChunkSlack()
    slack.fail_on["append_chunks"] = StreamNotOpen("message_not_in_streaming_state")
    await render(slack, [*text("Intro\n"), *text(long, message_id="m2")], long_answer_chars=2000)
    (upload,) = slack.named("upload_file")
    assert upload["content"].endswith("Step 119: " + "do the thing carefully " * 3 + "do the thing carefully")
    assert upload["filename"] in slack.named("post_message")[0]["text"]


async def test_a_close_slack_finds_too_long_still_ends_the_plan():
    slack = ChunkSlack()
    slack.fail_on["stop_chunks"] = SlackCallFailed("msg_too_long")
    await render(slack, [*tool("t1"), *text("The answer.")], task_display_mode="plan")
    _refused, retried = slack.named("stop_chunks")
    assert [c["title"] for c in retried["chunks"] if c["type"] == "plan_update"] == [plan_done(1)]
    assert {c["type"] for c in retried["chunks"]} <= {"plan_update", "task_update"}
    assert "The answer." in slack.chunk_text()


async def test_a_rate_limited_open_is_a_posted_answer_not_a_fallback_to_markdown():
    slack = ChunkSlack()
    slack.fail_on["start_chunks"] = SlackCallFailed("ratelimited")
    await render(slack, text("Hello"))
    assert slack.named("start_stream") == []
    assert [p["text"] for p in slack.named("post_message")] == ["Hello"]


async def test_the_channels_stop_cancels_the_turn_and_says_so():
    slack = ChunkSlack()
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    turn = FakeTurn(
        [START, *text("Working on it"), ToolCallStartEvent(tool_call_id="t1", tool_call_name="x")], hold=True
    )
    task = asyncio.create_task(renderer.render(turn))
    for _ in range(50):
        await asyncio.sleep(0)
    renderer.stop()
    await asyncio.wait_for(task, timeout=5)
    assert renderer.stopped and renderer.failed and turn.cancelled
    assert slack.chunk_text().endswith(STOPPED_NOTE)
    assert slack.tasks("t1")[-1]["status"] == "error"


async def test_a_shutdown_mid_reply_says_so_cleans_up_and_propagates():
    slack = ChunkSlack()
    renderer = SlackRenderer(slack, TARGET, append_interval_s=0.0)
    turn = FakeTurn([START, *text("Half"), ToolCallStartEvent(tool_call_id="t1", tool_call_name="x")], hold=True)
    task = asyncio.create_task(renderer.render(turn))
    for _ in range(50):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert turn.cancelled and renderer.failed
    assert slack.chunk_text().endswith(INTERRUPTED_NOTE)
    assert slack.tasks("t1")[-1]["status"] == "error"
    assert slack.named("set_status")[-1]["status"] == ""


async def test_a_reply_slack_will_not_take_at_all_does_not_raise():
    slack = FakeSlack(stream=False, posts=False)
    renderer = await render(slack, text("Hello"))
    assert renderer.answer_ts is None
    assert len(slack.named("post_message")) == 2  # the blocks, then the plain text fallback


async def test_a_broken_chunk_stream_is_closed_and_the_rest_posted():
    slack = ChunkSlack()
    slack.fail_on["append_chunks"] = RuntimeError("msg_too_long")
    await render(slack, text("one ", "two"))
    assert slack.named("stop_chunks") == [{"chunks": []}]
    assert "two" in slack.named("post_message")[0]["text"]


async def test_an_oversized_chunked_answer_is_a_lead_plus_the_file_or_cut_when_the_upload_fails():
    long = "\n".join(f"Step {i}: " + "do the thing carefully " * 4 for i in range(120))
    slack = ChunkSlack()
    await render(slack, [*tool(), *text(long)], long_answer_chars=2000)
    (upload,) = slack.named("upload_file")
    assert upload["content"] == long.strip()
    assert len(slack.chunk_text()) <= 2000 and upload["filename"] in slack.chunk_text()
    refused = ChunkSlack(uploads=False)
    await render(refused, text(long), long_answer_chars=2000)
    assert refused.chunk_text().endswith(TRUNCATED_NOTE)


def test_the_audience_of_a_channel_type():
    assert Audience.of_channel_type("im") is Audience.PERSONAL
    for kind in ("mpim", "channel", "group", None):
        assert Audience.of_channel_type(kind) is Audience.SHARED


async def test_a_footer_a_full_plain_stream_has_no_room_for_follows_as_its_own_message():
    long = "\n".join(f"Step {i}: " + "do the thing carefully " * 4 for i in range(200))
    slack = FakeSlack()
    # A long location name keeps the footer past the room a full stream has left.
    await render(slack, [NEEDED, *text(long)], long_answer_chars=12_000, location="#" + "offsite-planning-" * 70)
    assert len(slack.streamed()) <= 12_000
    (post,) = slack.named("post_message")
    assert "administrator" in json.dumps(post["blocks"])


async def test_an_artifacts_blob_is_read_off_its_own_url_shape_only():
    sha = "b" * 64
    events = [
        CustomEvent(
            name="ragbits.artifact", value={"id": "a", "name": "x.png", "mimeType": "image/png", "url": f"/blobs/{sha}"}
        ),
        CustomEvent(
            name="ragbits.artifact",
            value={"id": "b", "name": "y.png", "mimeType": "image/png", "url": f"https://evil.example/blobs/{sha}"},
        ),
        *text("Here."),
    ]
    renderer = await render(ChunkSlack(), events)
    assert [f.blob_id for f in renderer.files] == [sha, None]


async def test_suggested_questions_are_kept_for_the_asker_never_rendered():
    slack = ChunkSlack()
    asks = [f"Question {i}?" for i in range(7)]
    renderer = await render(
        slack, [CustomEvent(name="ragbits.followup_messages", value={"messages": [asks[0], *asks]}), *text("Done.")]
    )
    assert renderer.follow_ups == asks[:5]
    assert "Question" not in slack.everything()
