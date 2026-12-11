"""Typed AG-UI events → one Slack reply in the thread.

The renderer is handed a turn's events and a location in Slack — the thread, and the person whose
message it answers — and leaves one reply there. It knows nothing of who the turn ran as: whether
the reply is in a person's own DM or in a shared space is told to it (:class:`Audience`), and that
decides only what the reply may *say* — never what the turn may reach.

**Text** streams through Slack's ``chat.startStream`` / ``appendStream`` / ``stopStream`` as the
agent wrote it (the stream's text is Markdown), coalesced to about one append a second. Where the
stream methods are refused it is buffered and posted once as Block Kit (``blocks.py``), so headings,
links and tables render. An answer past ``long_answer_chars`` keeps a lead in the thread and the
whole uploaded as a ``.md`` file, or is cut with a note when the upload is refused (``long_answer.py``).

**Progress** — tool calls (``TOOL_CALL_START`` / ``TOOL_CALL_RESULT``, the readable label and failure
flag of ``ragbits.tool_display``), a multi-agent turn's subagents (the native ``SUBAGENTS``
``ACTIVITY_*`` card) and the runs of its declared sub-agents (``ragbits.subagent``: one card
per top-level run, taking over the card of the tool call that delegated to it) — is shown
as Slack's own task cards when the client can stream *chunks*
(:class:`ChunkStream`): ``task_update`` chunks beside ``markdown_text`` ones in the same message.
A stream cannot mix the two modes, so a reply is chunked from its first call or not at all; without
chunks progress is the assistant status line ("is using lookup…") it always was. A task shows its
label and status only; its details (what the call was asked, a subagent's summary, one line of a
sub-agent's output or its error) only in a person's own DM, and a tool's arguments or result — a
sub-agent's input, its text, its own calls and the sub-agents it calls in turn — never: the web UI is
where a call is inspected.

**What follows the answer**, in the same message: a connection the turn needed and does not have
(``connections.required``) — in a person's DM, where to connect it; in a shared space,
that the channel's administrator has to add it, since nobody's personal connection is borrowed there
unless the asker allows it afterwards — a file the turn produced (``files.generated``,
``ragbits.artifact``), named but never linked (its URL is the server's authenticated download, not a
link for a Slack audience), and the runtime's word that the previous reply was not saved.
Those notes go as Block Kit under the answer — a
``blocks`` chunk when chunked, Markdown appended to a plain stream, blocks after a posted answer.

**Never rendered**: reasoning and thinking, tool arguments and results, state and message
snapshots, raw events, usage and context gauges, compaction, and any custom event not named above.
What the turn proposed to remember, stored, withheld or interrupted for, the questions it suggests
asking next, and the files it produced are *kept* for the handler, which offers them to the asker
alone after the answer, or delivers the files (``delivery.py``) — :attr:`SlackRenderer.memory_proposals`,
:attr:`~SlackRenderer.interrupts`, :attr:`~SlackRenderer.follow_ups`, :attr:`~SlackRenderer.files`.

Whatever happens, the turn handle is cancelled on the way out — a reply nobody can deliver must not
keep the agent running. A turn stops early only through :meth:`SlackRenderer.stop` — a
Stop the channel accepted. A stream Slack finalises on its own (its ten-minute limit, a Stop pressed
by someone the channel refused) is not one: the reply continues as a posted message, so nothing the
agent goes on to say is lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from ag_ui.core import CustomEvent, EventType, RunErrorEvent
from slack_sdk.errors import SlackApiError

from .blocks import (
    MarkdownConverter,
    context_block,
    defuse_broadcasts,
    escape_mrkdwn,
    section_block,
    with_footer,
)
from .chunks import PlanUpdate, TaskDisplayMode
from .client import (
    AgentClient,
    SlackApiUnsupported,
    SlackCallFailed,
    SlackClient,
    StreamNotOpen,
    stream_call_error,
    stream_open_error,
)
from .config import CONNECTIONS_QUERY, DEFAULT_LONG_ANSWER_CHARS
from .i18n import tr
from .long_answer import (
    DOCUMENT_TITLE,
    POINTER_NOTE,
    TRUNCATED_NOTE,
    closed,
    cut_at_line,
    filename_now,
    split,
    truncate,
)
from .private import PERSONAL_ACCESS_EVENT

logger = logging.getLogger("serve")

# --- what the reply says ------------------------------------------------------------------------------

INTERNAL = "Something went wrong while running the agent."
NO_REPLY = "The agent finished without a reply."
NOT_FOUND = "You don't have access to this conversation."
BUSY = "Someone is replying in this thread right now — try again in a moment."
INTERRUPTED_NOTE = "_(interrupted — the server is restarting)_"
STOPPED_NOTE = "_(stopped)_"
#: How a reply names a location, or a connection, it was given no name for.
THIS_CHANNEL = "this channel"
A_CONNECTION = "A connection"
WAITING = "Waiting for confirmation"
WAITING_FOR_YOU = "Waiting for your confirmation."
CONNECT_PERSONAL = "*{name}* isn't connected yet — <{url}|connect it>."
CONNECT_PERSONAL_NO_URL = "*{name}* isn't connected yet — connect it in the Connections panel."
CONNECT_SHARED = "*{name}* isn't set up for {location} — ask an administrator."
#: The same where the asker may let the agent use their own access instead.
CONNECT_SHARED_OFFERED = "*{name}* isn't set up for {location}."
#: The quiet line under a location's first reply in a thread: whose access the answer used.
LOCATION_CONTEXT = "Using {location}'s access."
#: How much of one ``access.personal_required`` reason the asker's offer quotes.
_MAX_NEED_CHARS = 300
#: The plan block's title while the turn works (``task_display_mode="plan"``).
PLAN_WORKING = "Working on it"

FILE_PERSONAL = "📎 *{name}*{kind} — open it from this conversation in <{url}|the project>."
FILE_PERSONAL_NO_URL = "📎 *{name}*{kind} — kept with this conversation in the project."
FILE_SHARED = "📎 *{name}*{kind} — kept with this conversation in the project, for the people it is shared with."
IMAGE = "an image"

#: Slack's ``chat.postMessage`` ``text`` is capped at 4 000 characters; a long fallback is several.
_POST_CHUNK = 3_900
_ELLIPSIS = "…"
#: An over-long stream stops this far short of the limit, leaving room for what its close carries:
#: the closing fence and note, the notes under the answer, and the steps' final state.
_STREAM_TAIL_ROOM = 1_000
_MIN_STREAM_LEAD = 500
#: A stream's Markdown — every call's together — is capped at 12 000 characters by Slack.
_STREAM_MARKDOWN_MAX = 12_000
#: Streaming appends are coalesced to about one a second.
APPEND_INTERVAL_S = 1.0
THINKING = "is thinking…"
#: Slack shows at most 50 tasks in one message; a turn with more keeps the status line for the rest.
_MAX_TASKS = 50
_MAX_TASK_TITLE = 200
_MAX_TASK_TEXT = 1_000
_SUBAGENTS = "SUBAGENTS"
#: How much of a sub-agent's output, or its error, a finished card says (in a person's own DM).
_MAX_RUN_OUTPUT = 200
#: The fields of a sub-agent's structured output that read as its one-line summary, in preference order.
_SUMMARY_FIELDS = ("summary", "headline", "title", "answer", "message", "text", "description", "result")
#: The project's CUSTOM events the reply speaks for (``rb2.connections``, ``rb2.files``,
#: ``rb2.core``, ``rb2.memory``) — by name, so the channel imports none of those packages.
CONNECTION_REQUIRED_EVENT = "connections.required"
FILE_GENERATED_EVENT = "files.generated"
ARTIFACT_EVENT = "ragbits.artifact"
IMAGE_EVENT = "ragbits.image"
TOOL_DISPLAY_EVENT = "ragbits.tool_display"
#: One event of a declared sub-agent's run, wrapped: ``{runId, name, event}``, and on its
#: ``RUN_STARTED`` also ``label``, ``framework``, ``parentToolCallId`` and ``input``.
SUBAGENT_EVENT = "ragbits.subagent"
TURN_NOT_SAVED_EVENT = "ragbits.turn_not_saved"
MEMORY_PROPOSED_EVENT = "memory.proposed"
MEMORY_SAVED_EVENT = "memory.saved"
MEMORY_WITHHELD_EVENT = "memory.withheld"
#: Suggested next questions (the ragbits adapter's ``followup_messages``): ``{"messages": [str]}``.
FOLLOW_UPS_EVENT = "ragbits.followup_messages"
#: How many suggested questions are kept, and how long one may be — what a button can carry.
_MAX_FOLLOW_UPS = 5
_MAX_FOLLOW_UP_CHARS = 500


class Audience(Enum):
    """Who can read the reply — what it may say, not what the turn may reach.

    ``PERSONAL`` is a linked person's own 1:1 DM with the bot: the reply may name their own
    connections and point them at the project. ``SHARED`` is everything else — a channel, a group
    DM — where more people read than asked, and the reply names nobody's personal resources."""

    PERSONAL = "personal"
    SHARED = "shared"

    @classmethod
    def of_channel_type(cls, channel_type: str | None) -> Audience:
        """``im`` (a 1:1 DM) is personal; a group DM (``mpim``), a channel, or a type Slack did not
        say, is shared — the safe side of not knowing."""
        return cls.PERSONAL if channel_type == "im" else cls.SHARED


@dataclass(frozen=True)
class ReplyTarget:
    """Where the reply goes: the thread, and the Slack person whose message it answers — the
    stream's recipient, which Slack requires outside a DM. Who the turn *ran as* is not here."""

    team_id: str
    channel_id: str
    thread_ts: str
    user_id: str

    @classmethod
    def of(cls, msg: Any) -> ReplyTarget:
        """The target of an :class:`~rb2.slack.events.InboundMessage` (or anything shaped like one)."""
        return cls(team_id=msg.team_id, channel_id=msg.channel_id, thread_ts=msg.thread_ts, user_id=msg.user_id)


class TurnEvents(Protocol):
    """A running turn as the renderer reads it — :class:`rb2.core.runtime.TurnHandle` is one."""

    conversation_id: str

    def __aiter__(self) -> AsyncIterator[Any]: ...

    def cancel(self) -> None: ...


@runtime_checkable
class ChunkStream(Protocol):
    """Slack's streaming methods in *chunks* mode — ``markdown_text``, ``task_update`` and
    ``blocks`` chunks (``chat.startStream`` ``chunks=`` …). ``start_chunk_stream`` raises
    :class:`~rb2.slack.client.SlackApiUnsupported` where Slack refuses it, as ``start_stream`` does;
    the others raise what Slack said. :class:`WebChunkStream` is one over ``slack_sdk``."""

    async def start_chunk_stream(
        self,
        *,
        channel: str,
        thread_ts: str,
        recipient_team_id: str,
        recipient_user_id: str,
        chunks: list[dict[str, Any]],
    ) -> str: ...

    async def append_chunks(self, *, channel: str, ts: str, chunks: list[dict[str, Any]]) -> None: ...

    async def stop_chunk_stream(self, *, channel: str, ts: str, chunks: list[dict[str, Any]]) -> None: ...


class WebChunkStream:
    """:class:`ChunkStream` over a ``slack_sdk`` ``AsyncWebClient`` — ``SlackClient.web``, which asks
    the token provider on every call. Tasks render as ``task_display_mode`` says: a timeline (Slack's
    default) or one plan block."""

    def __init__(self, web: Any, task_display_mode: TaskDisplayMode = "timeline") -> None:
        self._web = web
        self._task_display_mode = task_display_mode

    async def start_chunk_stream(
        self,
        *,
        channel: str,
        thread_ts: str,
        recipient_team_id: str,
        recipient_user_id: str,
        chunks: list[dict[str, Any]],
    ) -> str:
        try:
            response = await self._web.chat_startStream(
                channel=channel,
                thread_ts=thread_ts,
                recipient_team_id=recipient_team_id,
                recipient_user_id=recipient_user_id,
                chunks=chunks,
                task_display_mode=self._task_display_mode,
            )
        except SlackApiError as exc:
            raise stream_open_error(exc) from exc
        return str(response["ts"])

    async def append_chunks(self, *, channel: str, ts: str, chunks: list[dict[str, Any]]) -> None:
        try:
            await self._web.chat_appendStream(channel=channel, ts=ts, chunks=chunks)
        except SlackApiError as exc:
            raise stream_call_error(exc) from exc

    async def stop_chunk_stream(self, *, channel: str, ts: str, chunks: list[dict[str, Any]]) -> None:
        try:
            await self._web.chat_stopStream(channel=channel, ts=ts, chunks=chunks or None)
        except SlackApiError as exc:
            raise stream_call_error(exc) from exc


class NativeChunkStream:
    """:class:`ChunkStream` over the channel's own agent client (:class:`~rb2.slack.client.AgentClient`,
    ``client.py``): the same ``chat.*Stream`` calls with the client's error sorting — a refusal is
    :class:`~rb2.slack.client.SlackApiUnsupported`, a stream Slack already finalised (a Stop pressed on
    it, its ten minutes up) is :class:`~rb2.slack.client.StreamNotOpen`, and the rest is
    :class:`~rb2.slack.client.SlackCallFailed`."""

    def __init__(self, client: AgentClient, task_display_mode: TaskDisplayMode = "timeline") -> None:
        self._client = client
        self._task_display_mode = task_display_mode

    async def start_chunk_stream(
        self,
        *,
        channel: str,
        thread_ts: str,
        recipient_team_id: str,
        recipient_user_id: str,
        chunks: list[dict[str, Any]],
    ) -> str:
        return await self._client.open_stream(
            channel=channel,
            thread_ts=thread_ts,
            recipient_team_id=recipient_team_id,
            recipient_user_id=recipient_user_id,
            chunks=chunks,
            task_display_mode=self._task_display_mode,
        )

    async def append_chunks(self, *, channel: str, ts: str, chunks: list[dict[str, Any]]) -> None:
        await self._client.append_chunks(channel=channel, ts=ts, chunks=chunks)

    async def stop_chunk_stream(self, *, channel: str, ts: str, chunks: list[dict[str, Any]]) -> None:
        await self._client.close_stream(channel=channel, ts=ts, chunks=chunks)


#: The answers Slack gives once a stream is no longer streaming — a Stop pressed on it
#: (``stopped_by_user``) or the documented ``message_not_in_streaming_state``, which also covers
#: Slack's own ten-minute limit. Nothing more can be sent to *that message*; it says nothing about
#: whether the turn should stop — whose Stop it was is the channel's to judge (``sessions.py``).
_STREAM_CLOSED = frozenset({"stopped_by_user", "message_not_in_streaming_state"})

#: How the renderer says what the agent is doing: ``THINKING`` when the turn starts, a step label
#: ("is using search…") while it works, ``""`` when it is done. The handler routes it to the thread's
#: agent session (``sessions.py``); left ``None`` it is the legacy assistant status line.
StatusSink = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class ConnectionNeeded:
    """A connection the turn wanted and the turn's identity does not have (``connections.required``)."""

    connection_id: str
    display_name: str


@dataclass(frozen=True)
class ProducedFile:
    """A file the turn produced, as far as the reply names it — no URL: the server's download is
    authenticated, and who may follow it is the conversation's business, not the Slack audience's."""

    name: str
    mime_type: str | None = None
    #: The rb2-files id or the artifact id — for a handler that delivers the file itself.
    file_id: str | None = None
    #: ``files.generated`` or ``ragbits.artifact``/``ragbits.image``.
    source: str = FILE_GENERATED_EVENT
    #: The blob an artifact's bytes are in — the sha256 of its ``/blobs/<sha256>`` URL, read off that
    #: shape only (any other URL names nothing the runtime can authorise, and is dropped).
    blob_id: str | None = None


class _Mode(Enum):
    CHUNKS = "chunks"  # chat.*Stream with chunks: text and tasks
    MARKDOWN = "markdown"  # chat.*Stream with markdown_text: text only, progress on the status line
    POST = "post"  # no stream (or no longer one): what is left is posted once at the end


@dataclass
class _Task:
    id: str
    #: The step's name, as the tool or its label gives it.
    name: str
    status: str = "in_progress"
    details: str | None = None
    output: str | None = None
    failed: bool = False
    #: How many calls of one tool this card stands for: repeated calls are one card.
    count: int = 1
    #: How many of them are still running: the card is complete once none is.
    running: int = 1
    #: The card stands for a declared sub-agent's run: its status is the run's.
    run: bool = False
    #: The details and output Slack already holds: it adds each update's to them rather than replacing them.
    shown_details: str = ""
    shown_output: str = ""

    @property
    def title(self) -> str:
        """The card's title — the step's name, and how many times it ran when more than once."""
        return _clip(self.name, _MAX_TASK_TITLE - 4) + (f" ×{self.count}" if self.count > 1 else "")

    def state(self) -> tuple[str, str, str | None, str | None]:
        """What the card shows, to tell whether an update changes it."""
        return self.title, self.status, self.details, self.output

    def add_detail(self, detail: str) -> None:
        """One more line of details — each call a card counts says its own; a line it already has is
        not said again, and the details stop growing at Slack's limit."""
        line = _clip(detail, _MAX_TASK_TEXT)
        lines = self.details.split("\n") if self.details else []
        if line in lines:
            return
        joined = "\n".join([*lines, line])
        if len(joined) <= _MAX_TASK_TEXT:
            self.details = joined
        elif not lines:
            self.details = line

    def chunk(self) -> dict[str, Any]:
        """The update to send: Slack appends ``details`` and ``output`` to what the card already
        says, so only what it does not say yet goes."""
        chunk: dict[str, Any] = {"type": "task_update", "id": self.id, "title": self.title, "status": self.status}
        details, self.shown_details = _unsaid(self.details, self.shown_details)
        if details:
            chunk["details"] = details
        output, self.shown_output = _unsaid(self.output, self.shown_output)
        if output:
            chunk["output"] = output
        return chunk


@dataclass
class _Subagents:
    rows: list[dict[str, Any]] = field(default_factory=list)


class SlackRenderer:
    """One turn's events → one Slack reply (see the module docstring).

    ``chunks`` is how task cards reach Slack; left ``None`` the client is used when it is a
    :class:`ChunkStream` itself, and without one the reply streams plain Markdown. ``project_url``
    is where a person signs in — named only in a :attr:`Audience.PERSONAL` reply. ``notice`` is a
    note the handler wants under the answer (the attachments that were skipped). ``location`` is how a
    shared reply names its location; ``context`` is a line said under the answer first — the location's
    context line on its first reply in a thread. ``byline`` is a mrkdwn line said before it: who asked a
    picked follow-up in a shared thread.

    After :meth:`render` the handler reads what the turn left for it: :attr:`answer_ts`,
    :attr:`failed`, :attr:`stopped`, :attr:`interrupts`, the memory outcomes, and what the reply
    named — :attr:`connections_needed`, :attr:`files`."""

    def __init__(  # noqa: PLR0913 — every knob is the handler's to set
        self,
        client: SlackClient,
        target: ReplyTarget,
        *,
        audience: Audience = Audience.SHARED,
        append_interval_s: float = APPEND_INTERVAL_S,
        long_answer_chars: int = DEFAULT_LONG_ANSWER_CHARS,
        notice: str = "",
        project_url: str | None = None,
        chunks: ChunkStream | None = None,
        status: StatusSink | None = None,
        location: str | None = None,
        context: str | None = None,
        task_display_mode: TaskDisplayMode = "timeline",
        personal_access: bool = False,
        byline: str | None = None,
    ) -> None:
        self._client, self._target = client, target
        # The asker may be offered their own access after this reply, so it doesn't say that
        # personal accounts are never used here.
        self._personal_access = personal_access
        # In a plan the tasks share one block, titled while the turn works and when it is done.
        self._plan = task_display_mode == "plan"
        self._plan_titled = False
        self._status_sink = status
        self._audience = audience
        self._interval = append_interval_s
        self._limit = long_answer_chars
        # Room left after the streamed lead for the closing fence, the ellipsis and the note.
        self._lead_budget = max(_MIN_STREAM_LEAD, long_answer_chars - _STREAM_TAIL_ROOM)
        self._notice = notice
        self._project_url = project_url if audience is Audience.PERSONAL else None
        self._chunks = chunks if chunks is not None else (client if isinstance(client, ChunkStream) else None)
        self._mode = _Mode.CHUNKS if self._chunks is not None else _Mode.MARKDOWN
        self._stream_ts: str | None = None
        self._frozen = False  # the stream reached the long-answer limit; the rest goes in the file
        self._sent = ""  # what the stream already carries
        self._text = ""  # everything the turn produced
        self._message_id: str | None = None
        self._last_flush = 0.0
        self._tasks: dict[str, _Task] = {}
        #: The card a tool's first call opened, and the later calls of it that card stands for.
        self._by_tool: dict[str, str] = {}
        self._aliases: dict[str, str] = {}
        self._dirty: dict[str, None] = {}  # task ids with an update not yet sent, in order
        self._subagents: dict[str, _Subagents] = {}
        #: A declared sub-agent's run id → the card that shows it.
        self._runs: dict[str, str] = {}
        #: How a shared reply names its location ("#travel", "this group DM") — never a person.
        self._location = location or tr(THIS_CHANNEL)
        # mrkdwn lines under the answer, in order — who asked and the location's context line first.
        self._footer: list[str] = [f"_{byline}_"] if byline else []
        if context:
            self._footer.append(f"_{escape_mrkdwn(context)}_")
        self._stop_requested = False
        #: The streams Slack finalised at the Stop the channel accepted — nothing more is said to them.
        self._finalized: tuple[str, ...] = ()
        #: Slack finalised this reply's stream (its ten minutes up, a Stop on it): the rest is posted.
        self._stream_closed = False
        #: How an over-long reply's lead ends — the file's note, or the cut's — once it is known.
        self._overflow_note: str | None = None
        self._handle: TurnEvents | None = None
        #: The ``ts`` of the message the answer is in — the stream's, or the first one posted.
        self.answer_ts: str | None = None
        #: The turn ended in ``RUN_ERROR``, or the rendering broke, or the turn was cut short.
        self.failed = False
        #: The turn was stopped — by the person in Slack, or through :meth:`stop`.
        self.stopped = False
        #: The interrupts of an ``interrupt`` outcome — the turn stopped for the asker's answer.
        self.interrupts: list = []
        #: What rb2-memory proposed to remember (``memory.proposed``), as candidate payloads, what
        #: it stored directly (``memory.saved``), by content, and why it kept something nowhere
        #: (``memory.withheld``) — all for the asker alone, after the answer.
        self.memory_proposals: list[dict] = []
        self.memories_saved: list[str] = []
        self.memories_withheld: list[str] = []
        #: The connections the turn asked for and its identity lacks, once each.
        self.connections_needed: list[ConnectionNeeded] = []
        #: What the turn said it needed the asker's own access for (``access.personal_required``), in order.
        self.personal_access_needed: list[str] = []
        #: The files the turn produced, as the reply names them.
        self.files: list[ProducedFile] = []
        #: What the agent suggests asking next (``ragbits.followup_messages``) — offered to the asker
        #: alone after the answer, never rendered in the thread.
        self.follow_ups: list[str] = []

    @property
    def audience(self) -> Audience:
        return self._audience

    @property
    def text(self) -> str:
        """The answer's text as the turn produced it — what a private answer offers to share, exactly."""
        return self._text.strip()

    def stop(self, *, finalized: tuple[str, ...] = ()) -> None:
        """End the turn early — a Stop the channel *accepted* (``sessions.py`` holds it to who may
        stop the work): the turn handle is cancelled and what was said so far stays. ``finalized``
        are the streams Slack already ended in answer to the click; a stream still open ends with a
        note. The only way a reply stops its turn: a stream Slack closes on its own (its ten minutes,
        someone else's Stop) is not one. Safe to call from any task on the loop, before or during
        :meth:`render`."""
        self._stop_requested = True
        self._finalized = tuple(finalized)
        if self._handle is not None:
            self._handle.cancel()

    async def render(self, handle: TurnEvents) -> None:
        self._handle = handle
        await self._status(THINKING)
        try:
            if not self._stop_requested:
                async for event in handle:
                    await self._on(event)
                    if self._stop_requested:
                        break
            if self._stop_requested:
                self.stopped = self.failed = True
                self._close_tasks("error", output="Stopped")
                await self._finish_stopped()
            else:
                self._close_tasks("error" if self.failed else "complete")
                await self._finish()
        except asyncio.CancelledError:
            # The channel is shutting down mid-reply: say so where the person is looking, best-effort.
            self.failed = True
            self._close_tasks("error")
            await self._finish(suffix=_paragraph(self._text) + tr(INTERRUPTED_NOTE))
            raise
        except Exception:
            logger.exception("Slack: rendering the reply failed (conversation=%s)", handle.conversation_id)
            self.failed = True
            self._close_tasks("error")
            await self._finish(suffix=_paragraph(self._text) + tr(INTERNAL))
        finally:
            handle.cancel()
            await self._status("")

    # --- the events ---------------------------------------------------------------------------------

    async def _on(self, event: Any) -> None:  # noqa: PLR0912 — one branch per event type the reply speaks for
        kind = event.type
        if kind == EventType.TEXT_MESSAGE_START:
            self._start_message(event.message_id)
        elif kind in (EventType.TEXT_MESSAGE_CONTENT, EventType.TEXT_MESSAGE_CHUNK):
            if kind == EventType.TEXT_MESSAGE_CHUNK and event.message_id:
                self._start_message(event.message_id)
            if event.delta:
                self._text += event.delta
                await self._maybe_flush()
        elif kind == EventType.TOOL_CALL_START:
            await self._tool_started(event.tool_call_id, event.tool_call_name)
        elif kind == EventType.TOOL_CALL_RESULT:
            # The result itself is the tool's business — only that the call is done is shown.
            await self._update_task(event.tool_call_id, done=True)
        elif kind in (EventType.ACTIVITY_SNAPSHOT, EventType.ACTIVITY_DELTA):
            await self._activity(event)
        elif kind == EventType.RUN_FINISHED:
            outcome = getattr(event, "outcome", None)
            if getattr(outcome, "type", None) == "interrupt":
                self.interrupts = list(outcome.interrupts)
                for interrupt in self.interrupts:
                    call = str(getattr(interrupt, "tool_call_id", None) or "")
                    task = self._tasks.get(self._aliases.get(call, call))
                    if task is not None:
                        task.status, task.output = "complete", tr(WAITING)
                        self._dirty[task.id] = None
        elif kind == EventType.CUSTOM:
            await self._custom(event)
        elif kind == EventType.RUN_ERROR:
            self.failed = True
            self._text += _paragraph(self._text) + error_text(event)
        # Everything else — reasoning, thinking, tool arguments, state, snapshots, raw, steps — is
        # the web UI's to show, or nobody's.

    def _start_message(self, message_id: str) -> None:
        """A new assistant message after text of another one starts a new paragraph — the web UI
        shows them as separate blocks, and run together they would read as one sentence."""
        if self._message_id is not None and message_id != self._message_id and self._text.strip():
            self._text += _paragraph(self._text)
        self._message_id = message_id

    async def _custom(self, event: CustomEvent) -> None:  # noqa: PLR0912 — one branch per event name
        value = event.value if isinstance(event.value, dict) else {}
        name = event.name
        if name == MEMORY_PROPOSED_EVENT:
            self.memory_proposals.extend(c for c in value.get("candidates") or [] if isinstance(c, dict))
        elif name == MEMORY_SAVED_EVENT and value.get("summary"):
            self.memories_saved.append(str(value["summary"]))
        elif name == MEMORY_WITHHELD_EVENT and value.get("reason"):
            self.memories_withheld.append(str(value["reason"]))
        elif name == CONNECTION_REQUIRED_EVENT:
            self._connection_needed(value)
        elif name == PERSONAL_ACCESS_EVENT:
            reason = " ".join(str(value.get("reason") or "").split())[:_MAX_NEED_CHARS]
            if reason not in self.personal_access_needed:
                self.personal_access_needed.append(reason)
        elif name == FILE_GENERATED_EVENT and value.get("name"):
            self._produced(ProducedFile(str(value["name"]), _str(value.get("mime_type")), _str(value.get("file_id"))))
        elif name == ARTIFACT_EVENT and value.get("name"):
            self._produced(
                ProducedFile(
                    str(value["name"]),
                    _str(value.get("mimeType")),
                    _str(value.get("id")),
                    ARTIFACT_EVENT,
                    blob_id=_blob_of(value.get("url")),
                )
            )
        elif name == IMAGE_EVENT:
            self._produced(
                ProducedFile(
                    tr(IMAGE), "image/*", _str(value.get("id")), IMAGE_EVENT, blob_id=_blob_of(value.get("url"))
                )
            )
        elif name == TOOL_DISPLAY_EVENT and value.get("toolCallId"):
            await self._update_task(
                str(value["toolCallId"]),
                label=_str(value.get("label")),
                detail=_str(value.get("detail")),
                failed=value.get("failed") is True,
            )
        elif name == SUBAGENT_EVENT:
            await self._subagent_run(value)
        elif name == FOLLOW_UPS_EVENT:
            for message in value.get("messages") or []:
                question = " ".join(str(message).split()) if isinstance(message, str) else ""
                if question and question not in self.follow_ups and len(self.follow_ups) < _MAX_FOLLOW_UPS:
                    self.follow_ups.append(question[:_MAX_FOLLOW_UP_CHARS])
        elif name == TURN_NOT_SAVED_EVENT and value.get("message"):
            self._footer.append(f"_{escape_mrkdwn(str(value['message']))}_")

    def _connection_needed(self, value: dict) -> None:
        connection_id = str(value.get("connection_id") or "")
        name = str(value.get("display_name") or connection_id or tr(A_CONNECTION))
        if not connection_id or any(c.connection_id == connection_id for c in self.connections_needed):
            return
        self.connections_needed.append(ConnectionNeeded(connection_id, name))
        shown = escape_mrkdwn(name)
        if self._audience is Audience.SHARED:
            template = tr(CONNECT_SHARED_OFFERED) if self._personal_access else tr(CONNECT_SHARED)
            line = template.format(name=shown, location=escape_mrkdwn(self._location))
        elif self._project_url:
            line = tr(CONNECT_PERSONAL).format(name=shown, url=self._project_url + CONNECTIONS_QUERY)
        else:
            line = tr(CONNECT_PERSONAL_NO_URL).format(name=shown)
        self._footer.append("🔌 " + line)

    def _produced(self, file: ProducedFile) -> None:
        self.files.append(file)
        name = escape_mrkdwn(file.name) if file.source != IMAGE_EVENT else tr(IMAGE)
        kind = f" ({escape_mrkdwn(file.mime_type)})" if file.mime_type and file.source != IMAGE_EVENT else ""
        if self._audience is Audience.SHARED:
            line = tr(FILE_SHARED).format(name=name, kind=kind)
        elif self._project_url:
            line = tr(FILE_PERSONAL).format(name=name, kind=kind, url=self._project_url)
        else:
            line = tr(FILE_PERSONAL_NO_URL).format(name=name, kind=kind)
        self._footer.append(line)

    # --- progress -----------------------------------------------------------------------------------

    async def _tool_started(self, tool_call_id: str, name: str) -> None:
        await self._status(f"is using {name}…")
        if self._mode is not _Mode.CHUNKS or tool_call_id in self._tasks or tool_call_id in self._aliases:
            return
        same = self._by_tool.get(name)
        if same is not None:
            # The same tool again: one card, counted (Slack would show the same line over and over).
            task = self._tasks[same]
            task.count += 1
            task.running += 1
            task.status = "in_progress"
            self._aliases[tool_call_id] = same
            self._dirty[same] = None
            await self._maybe_flush()
            return
        if len(self._tasks) >= _MAX_TASKS:
            return
        self._tasks[tool_call_id] = _Task(id=tool_call_id, name=name)
        self._by_tool[name] = tool_call_id
        self._dirty[tool_call_id] = None
        await self._maybe_flush()

    async def _update_task(
        self,
        task_id: str,
        *,
        done: bool = False,
        label: str | None = None,
        detail: str | None = None,
        failed: bool = False,
    ) -> None:
        task_id = self._aliases.get(task_id, task_id)
        task = self._tasks.get(task_id)
        if task is None:
            return
        before = task.state()
        if label:
            task.name = label
        if detail and self._audience is Audience.PERSONAL:
            task.add_detail(detail)
        if failed:
            task.failed, task.status = True, "error"
        elif done and task.status == "in_progress":
            task.running = max(task.running - 1, 0)
            if not task.running:
                task.status = "complete"
        if task.state() == before:
            return  # nothing Slack shows changed: a run's card already ended when its call returns
        self._dirty[task_id] = None
        await self._maybe_flush()

    async def _activity(self, event: Any) -> None:
        """The ``SUBAGENTS`` card: each subagent a task once it is under way (Slack's timeline does
        not show pending ones). Other activity types are the web UI's."""
        if getattr(event, "activity_type", None) != _SUBAGENTS:
            return
        card = self._subagents.setdefault(event.message_id, _Subagents())
        if event.type == EventType.ACTIVITY_SNAPSHOT:
            content = event.content if isinstance(event.content, dict) else {}
            card.rows = [dict(row) for row in content.get("subagents") or [] if isinstance(row, dict)]
        else:
            for op in getattr(event, "patch", None) or []:
                _apply_replace(card.rows, op)
        for row in card.rows:
            status = _SUBAGENT_STATUS.get(str(row.get("status") or ""))
            if status is None or not row.get("id"):
                continue
            task_id = f"{event.message_id}:{row['id']}"
            task = self._tasks.get(task_id)
            if task is None:
                if status == "in_progress":
                    await self._status(f"is working on {row.get('label') or 'a subtask'}…")
                if self._mode is not _Mode.CHUNKS or len(self._tasks) >= _MAX_TASKS:
                    continue
                task = self._tasks[task_id] = _Task(id=task_id, name=str(row.get("label") or "Subtask"))
                self._dirty[task_id] = None
            summary = _str(row.get("summary"))
            output = _clip(summary, _MAX_TASK_TEXT) if summary and self._audience is Audience.PERSONAL else None
            changed = (status, output) != (task.status, task.output)
            task.status, task.output = status, output
            if changed:
                self._dirty[task_id] = None
        await self._maybe_flush()

    async def _subagent_run(self, value: dict) -> None:
        """A declared sub-agent's run: one card from its ``RUN_STARTED`` to its
        ``RUN_FINISHED`` or ``RUN_ERROR``. Only those three of its events change what Slack shows —
        its text, its own tool calls and the sub-agents it calls in turn (nested inside its stream)
        are its card's to stand for, so a run streaming its text sends nothing."""
        run_id = _str(value.get("runId"))
        inner = value.get("event")
        if not run_id or not isinstance(inner, dict):
            return
        kind = inner.get("type")
        if kind == "RUN_STARTED":
            if run_id in self._runs:
                return
            title = _str(value.get("label")) or _str(value.get("name")) or "Sub-agent"
            await self._status(f"is working on {title}…")
            if self._mode is not _Mode.CHUNKS:
                return
            task = self._run_card(run_id, _str(value.get("parentToolCallId")))
            if task is None:
                return
            task.name, task.run, task.status, task.failed = title, True, "in_progress", False
            task.count, task.running, task.output = 1, 1, None
            self._runs[run_id] = task.id
        elif kind in ("RUN_FINISHED", "RUN_ERROR"):
            task = self._tasks.get(self._runs.get(run_id, ""))
            if task is None:
                return
            failed = kind == "RUN_ERROR"
            said = _one_line(inner.get("message")) if failed else run_summary(inner.get("result"))
            task.status, task.failed, task.running = ("error" if failed else "complete"), failed, 0
            # What a run found, or why it failed, is the asker's data: said in their own DM only.
            shown = said if said and self._audience is Audience.PERSONAL else None
            task.output = defuse_broadcasts(_clip(shown, _MAX_RUN_OUTPUT)) if shown else None
        else:
            return
        self._dirty[task.id] = None
        await self._maybe_flush()

    def _run_card(self, run_id: str, call: str | None) -> _Task | None:
        """The card a run is shown on. The tool call that delegated to it (``parentToolCallId``)
        already has one — Slack cannot take a card back — so the run takes that card over: one
        thing, shown one way. A call counted with other calls of its tool on one card
        leaves it for a card of its own first. With no such call, the run opens a card."""
        card = self._tasks.get(self._aliases.get(call, call)) if call else None
        if call is None or card is None or card.run:
            if len(self._tasks) >= _MAX_TASKS:
                return None
            card = self._tasks[f"subagent:{run_id}"] = _Task(id=f"subagent:{run_id}", name="")
            return card
        if card.count > 1:
            if len(self._tasks) >= _MAX_TASKS:
                return None  # the shared card goes on counting the call
            card = self._split_off(card, call)
        # A later call of the same tool opens a card of its own, not this run's.
        self._by_tool = {tool: task_id for tool, task_id in self._by_tool.items() if task_id != card.id}
        return card

    def _split_off(self, card: _Task, call: str) -> _Task:
        """``call``'s own card, out of ``card``, which counts it with other calls of its tool. A
        later call leaves for a new card keyed by its id; the card's first call keeps the card, and
        the others move to a new one, keyed by the first of them."""
        others = [alias for alias, task_id in self._aliases.items() if task_id == card.id and alias != call]
        if call != card.id:
            del self._aliases[call]
            own, rest = self._tasks.setdefault(call, _Task(id=call, name=card.name)), card
        elif others:
            rest = self._tasks[others[0]] = _Task(id=others[0], name=card.name, details=card.details)
            del self._aliases[rest.id]
            self._aliases.update(dict.fromkeys(others[1:], rest.id))
            self._by_tool = {tool: rest.id if to == card.id else to for tool, to in self._by_tool.items()}
            own = card
        else:
            return card
        running = rest is not card or rest.status == "in_progress"
        rest.count, rest.running = card.count - 1, max(card.running - 1, 0)
        if running:
            rest.status = "in_progress" if rest.running else ("error" if rest.failed else "complete")
        self._dirty[rest.id] = None
        return own

    def _close_tasks(self, status: str, *, output: str | None = None) -> None:
        """Nothing is left spinning when the reply ends: a task still under way is done — or failed,
        when the turn did. A sub-agent's run the end finds unfinished was cancelled, never done."""
        for task in self._tasks.values():
            if task.status == "in_progress":
                task.status = "error" if task.run else status
                if output:
                    task.output = output
                self._dirty[task.id] = None

    def _take_tasks(self) -> list[dict[str, Any]]:
        chunks = [self._tasks[task_id].chunk() for task_id in self._dirty if task_id in self._tasks]
        self._dirty.clear()
        if chunks and self._plan and not self._plan_titled:
            self._plan_titled = True
            chunks.insert(0, PlanUpdate(tr(PLAN_WORKING)).payload())
        return chunks

    # --- the stream ---------------------------------------------------------------------------------

    async def _maybe_flush(self) -> None:
        if self._mode is _Mode.POST:
            return
        tasks_waiting = self._mode is _Mode.CHUNKS and bool(self._dirty)
        text = ""
        if not self._frozen and len(self._text) > len(self._sent):
            if len(self._text) > self._limit:
                # Too long for one message: stream up to a line boundary near the limit, then stop —
                # the whole answer goes into the thread as a file when the turn finishes.
                lead = cut_at_line(self._text, self._lead_budget)
                self._frozen = True
                if len(lead) > len(self._sent) and lead.startswith(self._sent):
                    text = lead[len(self._sent) :]
            else:
                now = time.monotonic()
                # A task update goes out at once — a tool can run for a while with nothing else
                # happening — and takes the text so far with it, so the order on screen is the order
                # it happened in. Text alone waits for the interval.
                if tasks_waiting or self._stream_ts is None or now - self._last_flush >= self._interval:
                    text = self._text[len(self._sent) :]
        if not text and not tasks_waiting:
            return
        if self._mode is _Mode.MARKDOWN and not text:
            return
        await self._push(text, self._take_tasks() if tasks_waiting else [], final=False)
        self._last_flush = time.monotonic()

    async def _push(
        self, text: str, tasks: list[dict[str, Any]], *, final: bool, footer: list[dict[str, Any]] | None = None
    ) -> None:
        target = self._target
        try:
            if self._mode is _Mode.CHUNKS:
                chunks = _chunks(text, tasks, footer)
                assert self._chunks is not None
                if self._stream_ts is None:
                    self._stream_ts = await self._chunks.start_chunk_stream(
                        channel=target.channel_id,
                        thread_ts=target.thread_ts,
                        recipient_team_id=target.team_id,
                        recipient_user_id=target.user_id,
                        chunks=chunks,
                    )
                    self.answer_ts = self.answer_ts or self._stream_ts
                    if final:
                        await self._chunks.stop_chunk_stream(channel=target.channel_id, ts=self._stream_ts, chunks=[])
                elif final:
                    await self._chunks.stop_chunk_stream(channel=target.channel_id, ts=self._stream_ts, chunks=chunks)
                else:
                    await self._chunks.append_chunks(channel=target.channel_id, ts=self._stream_ts, chunks=chunks)
            elif self._stream_ts is None:
                self._stream_ts = await self._client.start_stream(
                    channel=target.channel_id,
                    thread_ts=target.thread_ts,
                    recipient_team_id=target.team_id,
                    recipient_user_id=target.user_id,
                    text=defuse_broadcasts(text),
                )
                self.answer_ts = self.answer_ts or self._stream_ts
                if final:
                    await self._client.stop_stream(channel=target.channel_id, ts=self._stream_ts, text="")
            elif final:
                await self._client.stop_stream(
                    channel=target.channel_id, ts=self._stream_ts, text=defuse_broadcasts(text)
                )
            else:
                await self._client.append_stream(
                    channel=target.channel_id, ts=self._stream_ts, text=defuse_broadcasts(text)
                )
            self._sent += text
        except SlackApiUnsupported as exc:
            if self._mode is _Mode.CHUNKS and self._stream_ts is None:
                # Chunks refused (an older workspace, a channel type): a plain Markdown stream may
                # still be on offer — the tasks fall back to the status line.
                logger.info("Slack: chunked streaming unavailable (%s) — streaming plain text", exc)
                self._mode = _Mode.MARKDOWN
                self._tasks.clear()
                self._dirty.clear()
                if text or final:
                    await self._push(text, [], final=final)
                return
            logger.info("Slack: streaming unavailable (%s) — replying with one message", exc)
            await self._abandon_stream()
        except Exception as exc:
            if isinstance(exc, StreamNotOpen) or _slack_error(exc) in _STREAM_CLOSED:
                # Slack finalised the stream — its ten minutes are up, or a Stop was pressed on it.
                # Neither stops the turn: a Stop the channel accepts arrives through `stop()`, and a
                # Stop it refused must not end the requester's work. The rest is posted.
                logger.info(
                    "Slack: the stream in %s was finalised (%s) — the rest follows as a message", target.channel_id, exc
                )
                self._stream_closed = True
                self._mode = _Mode.POST
                return
            if isinstance(exc, SlackCallFailed) and self._stream_ts is None:
                # Slack would not open the stream now (a rate limit, an auth failure): no stream to
                # close, and the answer is posted once instead.
                logger.warning(
                    "Slack: could not open a stream in %s (%s) — replying with one message",
                    target.channel_id,
                    exc.error,
                )
                self._mode = _Mode.POST
                return
            logger.exception("Slack: the streamed reply broke off — finishing with one message")
            await self._abandon_stream(tasks)

    async def _abandon_stream(self, tasks: list[dict[str, Any]] | None = None) -> None:
        """Slack will not take the rest of this stream. Close what is open — otherwise the message
        sits in its streaming state above the plain fallback forever — with the steps' last state,
        so a plan does not stay "working", then let ``_finish`` post the remainder as messages.
        Best-effort: the stream may be the very thing that just failed."""
        mode, self._mode = self._mode, _Mode.POST
        if self._stream_ts is None:
            return
        try:
            if mode is _Mode.CHUNKS and self._chunks is not None:
                await self._chunks.stop_chunk_stream(
                    channel=self._target.channel_id, ts=self._stream_ts, chunks=list(tasks or [])
                )
            else:
                await self._client.stop_stream(channel=self._target.channel_id, ts=self._stream_ts, text="")
        except Exception as exc:
            logger.debug("Slack: could not close the broken stream in %s: %s", self._target.channel_id, exc)

    async def _finish_stopped(self) -> None:
        """How a reply ends at an accepted Stop: an open stream is closed with what is left and a
        note. A stream Slack already ended takes nothing more, and Slack shows it as finished, so
        the note follows it as a message of its own. Nothing at all was said: nothing is posted."""
        if self._stream_ts is not None and (self._stream_closed or self._stream_ts in self._finalized):
            try:
                await self._client.post_message(
                    channel=self._target.channel_id, thread_ts=self._target.thread_ts, text=tr(STOPPED_NOTE)
                )
            except Exception:
                logger.warning("Slack: could not say the reply in %s was stopped", self._target.channel_id)
            return
        if self._stream_ts is None and not self._text.strip():
            return
        await self._finish(suffix=_paragraph(self._text) + tr(STOPPED_NOTE))

    async def _finish(self, *, suffix: str = "") -> None:
        self._text += suffix
        if self._mode in (_Mode.CHUNKS, _Mode.MARKDOWN) and self._stream_ts is not None:
            await self._finish_stream()
            if self._mode is not _Mode.POST:
                return  # delivered
            # The close failed: what it carried follows as messages, below.
        if self._frozen and self._stream_ts is not None:
            # The lead streamed and the stream is gone: the rest is in the file — its note (or the
            # cut's) still goes out, never the tail on its own.
            note = self._overflow_note or await self._overflow_note_now()
            await self._post_answer(note + self._notice)
            return
        # No stream (never started, or it broke): whatever is not yet delivered goes as messages.
        remaining = _continued(self._sent, self._text[len(self._sent) :]) if self._stream_ts is not None else self._text
        if not remaining.strip():
            if self._stream_ts is None and not self.interrupts:  # an interrupt is answered by its question
                await self._post_answer(tr(NO_REPLY) + self._notice)
            elif self._footer:
                await self._post_answer("", footer_only=True)
            return
        await self._post_answer(remaining + self._notice)

    async def _finish_stream(self) -> None:
        tasks = self._take_tasks() if self._mode is _Mode.CHUNKS else []
        if self._plan_titled and self._mode is _Mode.CHUNKS:
            tasks.append(PlanUpdate(plan_done(sum(task.count for task in self._tasks.values()))).payload())
        if self._frozen or len(self._text) > self._limit:
            body = await self._overflow_tail()
        elif not self._text.strip() and not self.interrupts:
            # Only task cards went out (a turn that called tools and said nothing): the reply still
            # says it ended, as a posted one would.
            body = tr(NO_REPLY) + self._notice
        elif not self._text.strip():
            # Stopped for a confirmation without a word: the reply says what it waits for, so it is
            # never an empty bubble above the card.
            body = tr(WAITING_FOR_YOU) + self._notice
        else:
            body = self._text[len(self._sent) :] + self._notice
        if self._mode is _Mode.CHUNKS:
            await self._push(body, tasks, final=True, footer=self._footer_blocks())
            return
        footer = self._footer_markdown()
        room = _STREAM_MARKDOWN_MAX - len(self._sent) - len(body) - 2
        fits = len(footer) <= room
        if footer and fits:
            body += _paragraph(self._sent + body) + footer
        await self._push(body, [], final=True)
        if footer and not fits and self._mode is _Mode.MARKDOWN:
            # The stream has no room left for it (a long answer used Slack's 12 000 characters):
            # the footer follows as a message of its own rather than going unsaid.
            await self._post_footer()

    async def _post_footer(self) -> None:
        try:
            await self._client.post_message(
                channel=self._target.channel_id,
                thread_ts=self._target.thread_ts,
                text=self._footer_markdown()[:_POST_CHUNK],
                blocks=with_footer([], self._footer_blocks()),
            )
        except Exception:
            logger.warning("Slack: could not post the notes under the reply in %s", self._target.channel_id)

    async def _overflow_tail(self) -> str:
        """How an over-long stream ends: its open fence closed, an ellipsis, and the note that the
        whole answer is attached — or that it was cut, when the upload is refused."""
        note = self._overflow_note or await self._overflow_note_now()
        tail = closed(self._sent + _ELLIPSIS)[len(self._sent) :]
        return f"{tail}\n\n{note}{self._notice}"

    async def _overflow_note_now(self) -> str:
        """Upload the whole over-long answer once; the note that says where it is, or that it was cut."""
        uploaded = await self._upload(self._text.strip(), filename := filename_now())
        self._overflow_note = tr(POINTER_NOTE).format(filename=filename) if uploaded else tr(TRUNCATED_NOTE)
        return self._overflow_note

    # --- the footer ---------------------------------------------------------------------------------

    def _footer_blocks(self) -> list[dict[str, Any]]:
        return [context_block(line) for line in self._footer]

    def _footer_markdown(self) -> str:
        # A plain stream's text is Markdown: the footer's mrkdwn bold (``*x*``) reads as emphasis
        # there, close enough, and its links are written as Slack's own ``<url|label>``, which the
        # stream renders.
        return "\n\n".join(self._footer)

    # --- posted messages ----------------------------------------------------------------------------

    async def _post_answer(self, body: str, *, footer_only: bool = False) -> None:
        """One posted message for ``body``, as Block Kit: a long body becomes its lead with the
        whole uploaded as a file; blocks Slack would refuse (too many tables, too much text) are cut
        with a note — and the whole uploaded, so nothing is lost. The footer follows the answer."""
        body = defuse_broadcasts(body)
        long = split(body, limit=self._limit) if not footer_only else None
        if long is not None:
            body = (
                f"{long.lead}\n\n{long.note}"
                if await self._upload(long.document, long.filename)
                else truncate(body, self._limit)
            )
        blocks, cut = MarkdownConverter.to_blocks_checked(body) if body else ([], False)
        if cut and long is None and await self._upload(body.strip(), filename := filename_now()):
            blocks[-1] = section_block(tr(POINTER_NOTE).format(filename=filename))
        blocks = with_footer(blocks, self._footer_blocks())
        fallback = MarkdownConverter.to_mrkdwn(body) or self._footer_markdown()
        if len(fallback) > _POST_CHUNK:
            fallback = fallback[: _POST_CHUNK - 1] + _ELLIPSIS
        try:
            ts = await self._client.post_message(
                channel=self._target.channel_id, thread_ts=self._target.thread_ts, text=fallback, blocks=blocks or None
            )
        except Exception:
            # Blocks Slack refused (`invalid_blocks`): the converted text, in message-sized pieces.
            logger.exception(
                "Slack: posting the reply as blocks failed in %s — posting it as text", self._target.channel_id
            )
            text = MarkdownConverter.to_mrkdwn(body)
            if self._footer:
                text += _paragraph(text) + self._footer_markdown()
            for start in range(0, len(text), _POST_CHUNK):
                ts = await self._post(text[start : start + _POST_CHUNK])
                self.answer_ts = self.answer_ts or ts
            return
        self.answer_ts = self.answer_ts or ts

    async def _post(self, text: str) -> str | None:
        try:
            return await self._client.post_message(
                channel=self._target.channel_id, thread_ts=self._target.thread_ts, text=text
            )
        except Exception:
            logger.exception("Slack: could not post the reply in %s", self._target.channel_id)
            return None

    async def _upload(self, document: str, filename: str) -> bool:
        try:
            await self._client.upload_file(
                channel=self._target.channel_id,
                thread_ts=self._target.thread_ts,
                content=document,
                filename=filename,
                title=tr(DOCUMENT_TITLE),
            )
        except Exception:
            logger.warning(
                "Slack: could not upload the full answer to %s (files:write granted?) — truncating it",
                self._target.channel_id,
                exc_info=True,
            )
            return False
        return True

    async def _status(self, status: str) -> None:
        if self._status_sink is not None:
            try:
                await self._status_sink(status)
            except Exception as exc:
                logger.debug("Slack: session status not set in %s: %s", self._target.channel_id, exc)
            return
        # Assistant status is a DM affordance; elsewhere Slack refuses it and the reply is unaffected.
        try:
            await self._client.set_status(
                channel=self._target.channel_id, thread_ts=self._target.thread_ts, status=status
            )
        except Exception as exc:
            logger.debug("Slack: status not set in %s: %s", self._target.channel_id, exc)


def error_text(event: RunErrorEvent) -> str:
    """What the person reads for a turn that ended in ``RUN_ERROR``. Two codes are client
    vocabulary and get a sentence; every other message is the runtime's own wording — the same text
    the web UI shows for the same failure (the runtime redacts credentials before it reaches here)."""
    if event.code == "not_found":
        return tr(NOT_FOUND)
    if event.code == "conversation_busy":
        return tr(BUSY)
    return event.message or tr(INTERNAL)


_SUBAGENT_STATUS = {"in_progress": "in_progress", "completed": "complete", "failed": "error"}


def run_summary(result: Any) -> str | None:
    """One line saying what a sub-agent's run found, from its structured output (``RUN_FINISHED``
    ``result``): the output when it is text or a number, else the first of its top-level fields
    that reads as a summary (``summary``, ``headline``, ``title`` …) when it is text. Never the
    structure itself — an output with no such field says nothing, and its card only that it is done."""
    if isinstance(result, dict):
        result = next((value for key in _SUMMARY_FIELDS if isinstance(value := result.get(key), str)), None)
    elif isinstance(result, (int, float)) and not isinstance(result, bool):
        result = str(result)
    if not isinstance(result, str):
        return None
    try:
        # A text output that is JSON after all (an agent answering with a serialised object): a blob.
        if isinstance(json.loads(result), (dict, list)):
            return None
    except ValueError:
        pass
    line = _one_line(result)
    return _clip(line, _MAX_RUN_OUTPUT) if line else None


def _one_line(text: Any) -> str | None:
    """The first non-blank line of ``text``, its whitespace collapsed."""
    if not isinstance(text, str):
        return None
    return next((" ".join(line.split()) for line in text.splitlines() if line.strip()), None)


def _apply_replace(rows: list[dict[str, Any]], op: Any) -> None:
    """One ``replace`` of a ``SUBAGENTS`` delta (``/subagents/<i>/<field>``) — the only op
    ``SubagentProgress.mark`` writes; anything else is left to the next snapshot."""
    if not isinstance(op, dict) or op.get("op") != "replace":
        return
    parts = str(op.get("path") or "").split("/")
    if len(parts) != 4 or parts[1] != "subagents" or not parts[2].isdigit():  # noqa: PLR2004
        return
    index = int(parts[2])
    if index < len(rows):
        rows[index][parts[3]] = op.get("value")


def _chunks(text: str, tasks: list[dict[str, Any]], footer: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = [{"type": "markdown_text", "text": defuse_broadcasts(text)}] if text else []
    chunks.extend(tasks)
    if footer:
        chunks.append({"type": "blocks", "blocks": footer[:50]})
    return chunks


def plan_done(steps: int) -> str:
    """The plan block's title once the turn is done."""
    return tr("Used {steps} step" if steps == 1 else "Used {steps} steps").format(steps=steps)


def _continued(sent: str, remaining: str) -> str:
    """What a stream did not deliver, as a message of its own — the agent's words as they are, with
    the code fence the stream stopped inside reopened so the rest still renders as code."""
    if remaining.strip() and sent.count("```") % 2:
        return "```\n" + remaining
    return remaining


def _paragraph(text: str) -> str:
    """What separates ``text`` from a new paragraph after it — nothing when there is no text."""
    if not text:
        return ""
    return "" if text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")


def _unsaid(text: str | None, said: str) -> tuple[str, str]:
    """What of ``text`` a task card does not say yet, given it says ``said`` — and what it says after.
    Text that does not carry on from ``said`` goes on a line of its own."""
    if not text or text == said:
        return "", said
    if text.startswith(said):
        return text[len(said) :], text
    more = f"\n{text}" if said else text
    return more, said + more


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split()) if "\n" not in text else text.strip()
    return text if len(text) <= limit else text[: limit - 1] + _ELLIPSIS


_BLOB_PATH = re.compile(r"/blobs/([0-9a-f]{64})")


def _blob_of(url: Any) -> str | None:
    match = _BLOB_PATH.fullmatch(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def _str(value: Any) -> str | None:
    return str(value) if isinstance(value, (str, int)) and str(value) else None


def _slack_error(exc: BaseException) -> str | None:
    """Slack's ``error`` code on a ``slack_sdk`` ``SlackApiError`` (``stopped_by_user``,
    ``invalid_chunks`` …); ``None`` for an exception that is not Slack's answer."""
    response: Any = getattr(exc, "response", None)
    if response is None:
        return None
    try:
        code = response.get("error")
    except Exception:
        return None
    return str(code) if code else None


__all__ = [
    "APPEND_INTERVAL_S",
    "NativeChunkStream",
    "StatusSink",
    "Audience",
    "ChunkStream",
    "ConnectionNeeded",
    "ProducedFile",
    "ReplyTarget",
    "SlackRenderer",
    "TurnEvents",
    "WebChunkStream",
    "error_text",
]
