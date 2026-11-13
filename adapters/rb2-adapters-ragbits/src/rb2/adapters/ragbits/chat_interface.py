"""Mount a whole, unmodified ragbits v1 ``ChatInterface`` on a ragbits app.

This is the application-level half of v1 compatibility: where the agent adapter reuses a v1
``Agent`` inside a ragbits-shaped server, this one serves the v1 *application* — the class a v1 app
runs with ``ragbits api run module:MyChat`` — with its own code untouched.

The translation has three parts:

- **the response stream.** ``chat()`` yields ``ChatResponse`` objects; dispatch is on
  ``content.get_type()``, not ``isinstance``, because v1 lets an app define its own
  ``ResponseContent`` subclasses. A type this adapter does not know becomes a namespaced CUSTOM
  event carrying the content verbatim — the frontend renders unknown CUSTOM events as a labeled
  card, so a custom response degrades to "visible but unstyled" rather than vanishing.
- **memory.** v1 hands the interface a ``ChatFormat`` history and never hands one back — its server
  appends the exchange itself. So does this adapter: the turn's user message and the assistant text
  it streamed are appended to the stored history, which is the conversation's new memory.
- **state.** ``ChatContext.state`` lives on the client in v1 and on the server here; the
  ``ragbits_chat`` extension (``state.py``) owns the table and the load/commit hooks, and this
  adapter is what fills in the new value — only after ``ChatInterface.verify_state`` accepts the
  signature the interface signed it with.

``ChatContext.message_id`` is the id of the assistant message being produced, which is what a v1
app keys its own feedback and telemetry off — so the adapter allocates it up front and streams the
reply under that same id.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import (
    ActivitySnapshotEvent,
    BaseEvent,
    CustomEvent,
    RunErrorEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.core.events import (
    ReasoningEndEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
)
from pydantic import ValidationError
from ragbits.chat.auth.types import User
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import ChatContext, ChatResponse, LiveUpdateType
from rb2 import WebChannel
from rb2.adapter import (
    AdapterCut,
    AppCut,
    ArtifactSink,
    ContextWindowExceededError,
    MemoryStamp,
    Rewritten,
    SubagentProgress,
    TurnContext,
    drain_artifacts,
    emit_artifact,
    journal_delta,
    last_user_message,
    new_id,
    require_screenable_path,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    settings_for,
    usage_event,
)

from .compaction import is_context_limit_error, trim_history
from .confirmations import confirmations_from_resume, run_finished, unanswered_user_text
from .state import EXTENSION_ID
from .uploads import attachments_message, context_attachments, context_attachments_message, upload_files
from .usage import model_of, provider_of

logger = logging.getLogger("serve")

_SDK_VERSION = sdk_version("ragbits-chat", "ragbits")

_MEMORY_SDK = "ragbits_chat"
#: Stamped onto every journal row this adapter writes.
_STAMP = MemoryStamp(sdk=_MEMORY_SDK, version=_SDK_VERSION)

_COMPACTED_MID_REPLY = (
    "The conversation grew past the model's context window. Its history has been shortened to fit "
    "— please send your message again."
)

#: The other overflow: nothing older than the recent tail to drop, so shortening the history is a
#: no-op and "send it again" would be wrong advice. Says what would actually help instead.
_TOO_LARGE_TO_COMPACT = (
    "This message is too large for the model's context window on its own, so shortening the earlier "
    "conversation cannot help — please try a shorter message or a smaller attachment."
)

#: ``activityType`` for the card v1 live updates and plan items render into. PLAN is a shape the
#: frontend already special-cases (a checklist of tasks), which is what a v1 plan item is.
PLAN_ACTIVITY = "PLAN"

#: Response types the ragbits protocol has no place for, and why. Dropped deliberately, not by
#: omission: ragbits mints and owns both ids, so echoing v1's would put two conflicting ids on the
#: wire for the same thing.
_SERVER_OWNED = {"message_id", "conversation_id"}

#: Cap on **one** reassembled chunked file. Every piece is held in memory until the last one lands.
#:
#: Shaped after ``rb2.core.artifacts``'s ``MAX_ATTACHMENT_*`` caps but a deliberately separate
#: number: those bound what an untrusted client may *upload*, this bounds what a trusted app may
#: *emit*, and a generated report is legitimately larger than a user's attachment. Tune them apart.
MAX_CHUNKED_BYTES = 25 * 1024 * 1024
#: The same cap expressed in base64 characters, which is what actually accumulates: the pieces are
#: held encoded and only decoded once the last one lands. Compared against the *encoded* length so
#: nothing rounds away — see :meth:`ChatResponseMapper._on_chunked`.
MAX_CHUNKED_ENCODED_CHARS = MAX_CHUNKED_BYTES * 4 // 3
#: Distinct chunked ids buffering at once. An app that starts files and never finishes them would
#: otherwise accumulate every one of them for the whole turn.
MAX_CONCURRENT_CHUNKED = 5
#: Pieces one file may be split into. Without it the byte cap is not a memory bound at all: every
#: piece occupies a dict entry regardless of size, so an app streaming millions of *empty* chunks
#: costs hundreds of MB of dict while the byte total stays at zero. It also bounds the legal
#: ``chunk_index`` range, since an index outside ``range(total)`` can never complete a file and only
#: exists to occupy an entry.
#:
#: **One turn's buffer is bounded by the product of these three**, not by any one: at most
#: ``MAX_CONCURRENT_CHUNKED`` files, each at most ``MAX_CHUNKED_ENCODED_CHARS`` of payload spread
#: over at most ``MAX_CHUNKS_PER_FILE`` entries. That is ~166 MB of base64 plus the dict overhead,
#: *per turn in flight* — a worker running N concurrent turns must be sized for N times it.
MAX_CHUNKS_PER_FILE = 10_000
#: How many refused ids are remembered. Remembering is only an optimisation — it keeps a refused
#: file's later chunks out of the buffer — so it must not become the accumulation it guards against:
#: an app streaming tens of thousands of ids would otherwise grow this set (and one warning per id)
#: without limit. Past the ceiling the concurrency cap alone holds the memory bound.
MAX_REFUSED_TRACKED = 100


class ChatResponseMapper:
    """Stateful mapper for ONE ``chat()`` call: v1 ``ChatResponse`` objects → AG-UI events.

    Pure except for :func:`rb2.core.artifacts.emit_artifact` (reassembled chunked content is
    handed to the turn's artifact sink, which the adapter drains). Everything it accumulates for
    the turn — the reply text, the last verified state, usage — is read off the attributes below
    once the stream ends.
    """

    def __init__(self, message_id: str, *, id_factory: Callable[[], str] | None = None) -> None:
        self._new_id = id_factory or new_id
        self.message_id = message_id
        self._text_open = False
        self._reasoning_id: str | None = None
        self._progress: SubagentProgress | None = None
        self._live_ids: set[str] = set()
        self._plan: dict[str, dict[str, Any]] = {}
        self._plan_id = self._new_id()
        self._chunks: dict[str, dict[str, Any]] = {}
        #: Chunked ids dropped this turn (too large, too many at once, malformed) — their remaining
        #: chunks are ignored rather than starting a fresh buffer. Capped; see :meth:`_refuse`.
        self._refused: set[str] = set()
        self._refused_capped = False
        #: The assistant's reply text, assembled for the memory the next turn continues from.
        self.text = ""
        #: The newest state whose signature verified — what gets persisted for the next turn.
        self.state: dict[str, Any] | None = None
        #: The newest ``UsageResponse`` payload (model -> MessageUsage-shaped dict).
        self.usage: dict[str, dict[str, Any]] = {}
        #: Confirmation requests raised this turn — reported to the client as run interrupts.
        self.confirmations: list[Any] = []
        #: The message of the first ``ErrorResponse`` the interface yielded, if any. Set means the
        #: turn already ended on a RUN_ERROR: the adapter stops consuming and emits nothing after.
        self.error: str | None = None
        #: Every non-text response, kept verbatim for a v1 ``history_persistence`` export, which
        #: takes them as ``extra_responses`` (see ``state._export``).
        self.extra_responses: list[Any] = []

    def map(self, response: ChatResponse) -> Iterator[BaseEvent]:
        content = response.content
        kind = content.get_type()
        if kind != "text":
            self.extra_responses.append(response)
        handler = getattr(self, f"_on_{kind}", None)
        if handler is not None:
            # Handlers that only record state (usage, state updates) return None rather than an
            # empty iterator — one missed return path would otherwise be a TypeError at runtime.
            events = handler(content)
            if events is not None:
                yield from events
            return
        if kind in _SERVER_OWNED:
            logger.debug("ragbits chat response %r ignored: ragbits owns that id", kind)
            return
        # An app-defined ResponseContent subclass, or a v1 type newer than this adapter. Namespaced
        # and forwarded verbatim rather than dropped — the frontend shows unknown CUSTOM events.
        yield CustomEvent(name=f"ragbits.{kind}", value=_dump(content))

    def finish(self) -> Iterator[BaseEvent]:
        yield from self._close_reasoning()
        yield from self._close_text()

    # --- text ------------------------------------------------------------------------------------

    def _on_reasoning(self, content: Any) -> Iterator[BaseEvent]:
        """A streaming reasoning delta → ragbits's **native** ``REASONING_*`` events.

        v1's response union has no reasoning type, so apps that stream a model's thinking define
        their own ``ResponseContent`` with ``get_type() == "reasoning"`` and a ``delta`` field
        (a ``ReasoningContent`` subclass is the case this was written against). Without this it would
        fall through to the generic CUSTOM path and render as a raw JSON card, even though ragbits has
        first-class reasoning events and a collapsible panel for them.

        Anything calling itself ``reasoning`` but not carrying a ``delta`` is left to the CUSTOM
        path — better an unstyled card than text silently dropped into the wrong panel.
        """
        delta = getattr(content, "delta", None)
        if not isinstance(delta, str) or not delta:
            yield CustomEvent(name="ragbits.reasoning", value=_dump(content))
            return
        if self._reasoning_id is None:
            self._reasoning_id = self._new_id()
            yield ReasoningStartEvent(message_id=self._reasoning_id)
            yield ReasoningMessageStartEvent(message_id=self._reasoning_id, role="reasoning")
        yield ReasoningMessageContentEvent(message_id=self._reasoning_id, delta=delta)

    def _close_reasoning(self) -> Iterator[BaseEvent]:
        if self._reasoning_id is not None:
            yield ReasoningMessageEndEvent(message_id=self._reasoning_id)
            yield ReasoningEndEvent(message_id=self._reasoning_id)
            self._reasoning_id = None

    def _on_text(self, content: Any) -> Iterator[BaseEvent]:
        if not content.text:
            return
        yield from self._close_reasoning()  # thinking ends where the answer begins
        if not self._text_open:
            self._text_open = True
            yield TextMessageStartEvent(message_id=self.message_id, role="assistant")
        self.text += content.text
        yield TextMessageContentEvent(message_id=self.message_id, delta=content.text)

    def _close_text(self) -> Iterator[BaseEvent]:
        if self._text_open:
            self._text_open = False
            yield TextMessageEndEvent(message_id=self.message_id)

    def _on_clear_message(self, content: Any) -> Iterator[BaseEvent]:
        """v1's "throw away what you have shown so far and start over".

        AG-UI has no retraction: an event already delivered has already rendered. The closest
        honest behaviour is to end the current block and start a new one — and to drop the text
        from the memory the next turn sees, so the model is not told it said something the user was
        shown being replaced.
        """
        yield from self._close_text()
        self.text = ""
        self.message_id = self._new_id()

    # --- citations, images, suggestions ----------------------------------------------------------

    def _on_reference(self, content: Any) -> Iterator[BaseEvent]:
        yield CustomEvent(
            name="ragbits.reference",
            value={"title": content.title, "content": content.content, "url": content.url},
        )

    def _on_image(self, content: Any) -> Iterator[BaseEvent]:
        yield CustomEvent(name="ragbits.image", value={"id": content.id, "url": content.url})

    def _on_followup_messages(self, content: Any) -> Iterator[BaseEvent]:
        yield CustomEvent(name="ragbits.followup_messages", value={"messages": list(content.messages)})

    def _on_conversation_summary(self, content: Any) -> Iterator[BaseEvent]:
        yield CustomEvent(name="ragbits.conversation_summary", value={"summary": content.summary})

    # --- progress ---------------------------------------------------------------------------------

    def _on_live_update(self, content: Any) -> Iterator[BaseEvent]:
        """A named step that starts and finishes — the SUBAGENTS card is that shape exactly.

        (The card is named for its first use, a multi-agent fan-out; what it renders is a list of
        labelled rows with a status glyph, which is what a v1 live update is.)
        """
        progress = self._live_progress()
        status = "completed" if content.type is LiveUpdateType.FINISH else "in_progress"
        label = content.content.label
        summary = content.content.description
        if content.update_id not in self._live_ids:
            self._live_ids.add(content.update_id)
            progress.add(content.update_id, label, status=status, summary=summary)
            yield progress.snapshot()
            return
        yield progress.mark(content.update_id, status, summary=summary)

    def _live_progress(self) -> SubagentProgress:
        if self._progress is None:
            self._progress = SubagentProgress(message_id=self._new_id())
        return self._progress

    def _on_plan_item(self, content: Any) -> Iterator[BaseEvent]:
        """One task of a plan. v1 re-yields the whole task on every status change, so the card is
        rebuilt as a snapshot each time — the task list is small and this keeps ordering stable."""
        task = content.task
        self._plan[task.id] = {"id": task.id, "description": task.description, "status": str(task.status.value)}
        yield ActivitySnapshotEvent(
            message_id=self._plan_id,
            activity_type=PLAN_ACTIVITY,
            content={"tasks": list(self._plan.values())},
        )

    # --- state, usage, errors ----------------------------------------------------------------------

    def _on_state_update(self, content: Any) -> None:
        """Accept the new state only if it carries the interface's own signature.

        v1 signs state because it round-trips through the client. Here it never leaves the server,
        so the check cannot fail for an honest interface — which is exactly why a failure is worth
        refusing on: it means the state was built by something other than ``create_state_update``.
        """
        if not ChatInterface.verify_state(content.state, content.signature):
            logger.warning("ragbits chat state update rejected: signature does not verify — state not persisted")
            return
        self.state = dict(content.state)

    def _on_usage(self, content: Any) -> None:
        self.usage = {model: _dump(usage) for model, usage in content.usage.items()}

    def _on_error(self, content: Any) -> Iterator[BaseEvent]:
        """v1's mid-stream error notice → AG-UI's **terminal** RUN_ERROR.

        The two protocols disagree about what this is. In v1 an ``ErrorResponse`` is just another
        response type — its own client ignores it, and an interface may keep streaming afterwards.
        In AG-UI, RUN_ERROR ends the run: the frontend's reducer records the error and sets the
        conversation to ``error``, and anything that follows is undefined (a trailing RUN_FINISHED
        resets the status straight back to ``idle``, so the failed turn reads as a success).

        There is no honest way to have both, so the terminal reading wins and :attr:`error` tells
        the adapter to stop. Both open blocks are closed *before* the error so the partial reply
        renders as a finished message rather than a stuck spinner.
        """
        self.error = content.message
        yield from self._close_reasoning()
        yield from self._close_text()
        yield RunErrorEvent(message=content.message)

    def _on_confirmation_request(self, content: Any) -> None:
        self.confirmations.append(content.confirmation_request)

    # --- chunked content ----------------------------------------------------------------------------

    def _on_chunked_content(self, content: Any) -> None:
        """Reassemble a base64 file streamed in pieces, then hand it to the turn's artifact sink.

        The adapter drains the sink into ``ragbits.artifact`` events just before RUN_FINISHED, so
        the bytes land in the tenant's blob store and the event log carries a link, not the file.

        **Every piece is held until the last one arrives**, which is what makes this the one place in
        the chat path that accumulates without a natural bound. The caps below
        (:data:`MAX_CHUNKED_BYTES`, :data:`MAX_CONCURRENT_CHUNKED`) are the adapter standing between
        a misbehaving app and the worker's memory. A refused file is dropped with a log line naming
        it, never raised: the reply is usually mid-stream by the time a file finishes, and losing a
        working answer over a missing attachment is the worse trade.

        The stream's shape is decided by its **first** chunk. A later one disagreeing about
        ``total_chunks`` is the app's bug, and trusting whichever arrived last would let a stream
        assemble early — or never.
        """
        if content.id in self._refused:
            return  # already dropped this turn; its remaining chunks are noise
        if content.total_chunks < 1:
            self._refuse(content.id, f"total_chunks={content.total_chunks} is not a chunk count")
            return
        if content.total_chunks > MAX_CHUNKS_PER_FILE:
            # A dict entry per piece, whatever each piece weighs — so the piece *count* has to be
            # capped independently of the byte total, or a file declared in a million parts costs a
            # million entries before a single byte is counted.
            self._refuse(content.id, f"total_chunks={content.total_chunks} exceeds {MAX_CHUNKS_PER_FILE}")
            return
        pending = self._chunks.get(content.id)
        if pending is None:
            if len(self._chunks) >= MAX_CONCURRENT_CHUNKED:
                self._refuse(content.id, f"more than {MAX_CONCURRENT_CHUNKED} files were streaming at once")
                return
            pending = self._chunks.setdefault(
                content.id, {"parts": {}, "mime": content.mime_type, "total": content.total_chunks, "encoded": 0}
            )
        elif content.total_chunks != pending["total"]:
            logger.warning(
                "ragbits chunked content %r: chunk %d says total_chunks=%d, the first said %d — keeping the first",
                content.id,
                content.chunk_index,
                content.total_chunks,
                pending["total"],
            )

        if not 0 <= content.chunk_index < pending["total"]:
            # An index outside the declared range can never complete the file — `len(parts)` would
            # pass `total` without every slot being filled — so it can only occupy an entry. Refusing
            # the index rather than the file keeps one stray chunk from discarding a good stream.
            logger.warning(
                "ragbits chunked content %r: chunk_index %d is outside range(%d) — ignored",
                content.id,
                content.chunk_index,
                pending["total"],
            )
            return

        if content.chunk_index in pending["parts"]:
            # Overwriting would double-count the size below, and `len(parts)` would never reach
            # `total`, so the file would be held all turn and then reported as never completed.
            logger.warning("ragbits chunked content %r: duplicate chunk %d — ignored", content.id, content.chunk_index)
            return

        # The **encoded** length, counted as-is. Estimating the decoded size instead
        # (`len * 3 // 4`, core's `_estimated_bytes` technique) floors to zero for anything under
        # four characters, so a flood of empty or one-character chunks accumulated entries forever
        # while the total it was checked against stayed at zero. Encoded chars are also what is
        # actually resident — the pieces are held as base64 until the last one lands.
        pending["encoded"] += len(content.data)
        if pending["encoded"] > MAX_CHUNKED_ENCODED_CHARS:
            self._refuse(content.id, f"it exceeds the {MAX_CHUNKED_BYTES // (1024 * 1024)} MB limit for one file")
            return

        pending["parts"][content.chunk_index] = content.data
        if len(pending["parts"]) < pending["total"]:
            return
        self._chunks.pop(content.id, None)
        # Assembly is where this peaks: the parts, the string joining them, and the decoded bytes
        # all exist at once — three copies of a file already allowed to be MAX_CHUNKED_BYTES. Each
        # is dropped the moment it is consumed, so the peak is the one copy the sink needs rather
        # than three held until the method returns.
        parts: dict[int, str] = pending.pop("parts")
        joined = "".join(parts[i] for i in sorted(parts))
        del parts
        try:
            data = base64.b64decode(joined, validate=True)
        except (binascii.Error, ValueError):
            logger.warning("ragbits chunked content %r is not valid base64 — dropped", content.id)
            return
        finally:
            del joined
        emit_artifact(content.id, data, pending["mime"])

    def _refuse(self, chunk_id: str, why: str) -> None:
        """Drop a chunked file for the rest of the turn, and remember that we did.

        Any pending buffer is released here, not at each call site: a file can be refused *after*
        it started accumulating (a later chunk carrying a bogus ``total_chunks``, the byte cap
        tripping mid-stream), and a refused file whose buffer survived would occupy a concurrency
        slot for the rest of the turn and then be misreported by :meth:`unfinished_chunks` as one
        the app never completed.

        Remembering matters: without it, the file's remaining chunks would start a *new* buffer as
        soon as a concurrency slot freed, and that partial file would then be held to the end of the
        turn and reported as one the app "never completed" — which is a different thing from one the
        adapter refused, and would send whoever reads the log looking in the wrong place.

        But remembering is only an optimisation, and it is capped, because a set that grows once per
        refused id is the same unbounded accumulation this whole method exists to prevent — plus one
        log line each. Past :data:`MAX_REFUSED_TRACKED` we stop recording and stop logging;
        :data:`MAX_CONCURRENT_CHUNKED` still bounds what is actually held in memory.
        """
        self._chunks.pop(chunk_id, None)
        if len(self._refused) < MAX_REFUSED_TRACKED:
            self._refused.add(chunk_id)
            logger.warning("ragbits chunked content %r dropped: %s", chunk_id, why)
        elif not self._refused_capped:
            self._refused_capped = True
            logger.warning(
                "ragbits chunked content: more than %d files refused this turn — no longer logging "
                "each one (the newest was %r: %s)",
                MAX_REFUSED_TRACKED,
                chunk_id,
                why,
            )

    def unfinished_chunks(self) -> list[str]:
        """Ids of files the interface started streaming and never completed.

        Deliberately excludes files this mapper *refused* (:meth:`_refuse` logged those with their
        own reason at the time) — "the app stopped sending" and "we stopped accepting" are different
        failures and should not read as the same one.
        """
        return sorted(self._chunks)


@dataclass
class RagbitsChatAdapter:
    """Serves one ragbits v1 ``ChatInterface`` instance as a ragbits agent."""

    interface: ChatInterface
    sdk: str = "ragbits_chat"
    # Context-window rescue (ADR 0015), memory-only: the interface owns its agent, so a failed
    # turn cannot be retried here — only the stored history can be shortened so the next one fits.
    autocompact: bool = True
    # The interface's v1 ``history_persistence``, moved here by ``serve_chat_interface`` so v1's own
    # pre-commit call cannot fire — the extension runs it post-commit instead.
    history_persistence: Any = None
    # Private input to an application-owned transactional compatibility exporter.
    capture_legacy_record: bool = False
    # How this turn's uploads reach the interface (ADR 0101). Off: appended to the v1 history as one
    # ``image_url``-shaped user message — the only shape a bare v1 app can read. On: put on
    # ``ChatContext.attachments`` in the shape v1's own browser used, for an interface whose ``chat``
    # reads them there and renders a document as a document itself; the accepted files are then
    # retained in memory as provider-native parts so later turns still see them. Named at mount
    # through ``serve_chat_interface(..., attachments_in_context=True)``.
    attachments_in_context: bool = False
    # setup() is awaited once, lazily. The lock matters: two conversations can open concurrently,
    # and a bare flag around an await would let both run it (v1's own server calls it exactly once).
    _setup_done: bool = field(default=False, init=False, repr=False)
    _setup_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _handle_uploads(self, run_input: Any, ctx: TurnContext, *, resuming: bool) -> None:
        """Feed this turn's uploads to the interface's ``upload_handler``, one file at a time.

        v1 receives uploads on a separate multipart endpoint, so the handler expects a FastAPI
        ``UploadFile``; ragbits carries them inline on the run, so one is synthesized per attachment.
        Handler acceptance is required before the interface sees the file (ADR 0097) — on a
        confirmation resume as well, where the file sits on the replayed user message rather than
        the tail. An upload handler may validate content or permissions, so failure must stop the
        turn. The files are synthesized even without a handler: that decode is what refuses a data
        source that is not base64 before either delivery could forward it (``uploads.upload_files``).

        **Cancellation reaches this loop, not into a synchronous handler.** A cancelled turn raises
        out of the ``await`` below, so no *further* file is handed over — but ``asyncio.to_thread``
        cannot stop a thread that is already running, so a sync handler finishes and its side effects
        land regardless. That is a property of synchronous Python, not a gap here; an ``async def``
        handler is cancelled properly, and one that is not gets named at boot by
        :func:`_warn_if_upload_handler_cannot_be_cancelled`.
        """
        uploads = upload_files(run_input, resuming=resuming)
        handler = self.interface.upload_handler
        if handler is None:
            return
        for upload in uploads:
            try:
                if inspect.iscoroutinefunction(handler):
                    await handler(upload)
                else:
                    outcome = await asyncio.to_thread(handler, upload)
                    if inspect.isawaitable(outcome):
                        await outcome
            except Exception as exc:
                logger.exception(
                    "ragbits upload_handler refused %r (conversation=%s)",
                    upload.filename,
                    ctx.conversation_id,
                )
                # Do not expose arbitrary handler exception text (credentials, service details).
                raise ValueError("An attachment could not be accepted. Remove it or try again.") from exc

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        require_screenable_path(opaque=True)
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        if not self._setup_done:
            # v1 calls setup() once, after construction and before the first chat(). Doing it here
            # rather than at import keeps model loading / vector-store connections off the boot path.
            async with self._setup_lock:
                if not self._setup_done:
                    await self.interface.setup()
                    self._setup_done = True

        prior: list[dict] = json.loads(ctx.memory) if ctx.memory else []
        user = last_user_message(run_input)
        # On a confirmation resume the previous turn stored no memory, so its question survives only
        # in the frontend's replayed messages — see ``confirmations``.
        approvals = confirmations_from_resume(run_input)
        message = user[1] if user else (unanswered_user_text(run_input) if approvals else "")

        # `resuming` matters: on a confirmation resume the trailing message is v1's assistant
        # summary, and the upload survives only on the replayed last *user* message — same walk
        # the agent adapters do, and the reason ``uploads._resumed_attachment_parts`` exists.
        # Without it the approved rerun executes with no attachment in history and the file is
        # permanently absent from the interface's memory.
        resuming = bool(approvals)
        attachments: list[dict[str, str]] | None = None
        if self.attachments_in_context:
            # Translated first: a linked or unsupported file refuses the turn here, before the
            # upload handler could act on a sibling file. How many files a message may carry is the
            # request gate's to refuse, before anything streams, against the application's
            # upload limits (ADR 0102) — not re-counted here.
            attachments = context_attachments(run_input, resuming=resuming)
            uploads = None
        else:
            uploads = attachments_message(run_input, resuming=resuming)
        history = [*prior, uploads] if uploads else prior
        # v1's upload contract is a separate endpoint calling upload_handler (the app indexes the
        # file, then the user asks about it); ragbits carries uploads inline on the run, so the
        # handler is invoked here instead, whichever way the files are then delivered (ADR 0097).
        await self._handle_uploads(run_input, ctx, resuming=resuming)

        scratch = ctx.extras.setdefault(EXTENSION_ID, {})
        chat_context = _chat_context(ctx, scratch, approvals)
        if attachments is not None:
            chat_context.attachments = attachments

        mapper = ChatResponseMapper(chat_context.message_id or new_id())
        native_context = (
            json.loads(
                chat_context.model_dump_json(
                    include={"conversation_id", "message_id", "user", "user_settings", "timezone", "tool_confirmations"}
                )
            )
            if self.capture_legacy_record
            else None
        )
        native_responses: list[dict] = []
        native_frames: list[dict] = []
        # RUN_STARTED above. Counts this adapter's stream only: core's log-only records at the head
        # of the stored turn (the user message, a resume's `ragbits.resume_decisions`) are not in it.
        native_event_count = 1
        native_complete = False
        # This turn's capability tools reach the interface through ``connected_tools()`` /
        # ``build_context()``, off the ambient set the runtime installed (ADR 0038) — the
        # ChatInterface owns its agent and its prompt, so there is no argument to pass them through.
        token = set_artifact_sink(ArtifactSink())
        try:
            try:
                # `aclosing` because the loop below can leave early: an ErrorResponse ends the run,
                # and an abandoned async generator would otherwise run its cleanup at GC time,
                # outside the turn (and outside the ContextVars reset in the `finally`).
                async with aclosing(self.interface.chat(message, list(history), chat_context)) as responses:
                    async for response in responses:
                        extra_index = None
                        if self.capture_legacy_record and response.get_type() not in {
                            "text",
                            "state_update",
                            *_SERVER_OWNED,
                        }:
                            extra_index = len(native_responses)
                            native_responses.append({"type": response.get_type(), "content": _dump(response.content)})
                        frame = {
                            "type": response.get_type(),
                            "extra_index": extra_index,
                            "start": native_event_count,
                            "end": native_event_count,
                            "mapped": False,
                        }
                        if self.capture_legacy_record:
                            native_frames.append(frame)
                        for event in mapper.map(response):
                            native_event_count += 1
                            frame["end"] = native_event_count
                            yield event
                        frame["mapped"] = True
                        frame["message_id"] = mapper.message_id
                        if mapper.error is not None:
                            break  # RUN_ERROR is terminal — see ChatResponseMapper._on_error
            except (asyncio.CancelledError, GeneratorExit):
                # The consumer stopped the turn mid-reply (a browser "stop", a reload, a closed tab
                # — ADR 0013). The reply never completed, so it is not stored; the user's message
                # *was* delivered and the replay shows it, so the next turn has to see it too —
                # otherwise the model denies a message the user is looking at. Same rule as an
                # empty reply in ``_finalize``.
                _remember_interrupted(ctx, prior, history, message, chat_context)
                # The state the interface already streamed stands. An application that settles its
                # own bookkeeping first (which confirmations a resume decided, before running them)
                # must not have that undone because the user stopped the reply.
                if mapper.state is not None:
                    ctx.extras.setdefault(EXTENSION_ID, {})["new_state"] = mapper.state
                raise
            except Exception as exc:
                if not self.autocompact or not is_context_limit_error(exc):
                    raise
                # Memory-only rescue (ADR 0015): the interface owns its agent, so this adapter
                # cannot re-run it. Shorten the stored history so the user's NEXT message fits, and
                # fail this turn readably. Trimming rather than summarizing for the same reason —
                # there is no LLM in reach here.
                logger.info(
                    "context window exceeded (conversation=%s) — trimming the stored history",
                    ctx.conversation_id,
                )
                shortened = trim_history(history)
                if shortened is history:
                    # Nothing before the recent tail to drop: the overflow *is* the tail — one
                    # pasted document, one inline image. Rewriting memory to itself would leave
                    # every later turn failing the same way with no signal, so fail now and say
                    # what would actually help.
                    logger.warning(
                        "context window exceeded but the stored history cannot be shortened "
                        "(conversation=%s) — the latest message overflows on its own",
                        ctx.conversation_id,
                    )
                    raise ContextWindowExceededError(_TOO_LARGE_TO_COMPACT) from exc
                ctx.memory_outcome = AppCut(full=json.dumps(shortened).encode(), stamp=_STAMP)
                raise ContextWindowExceededError(_COMPACTED_MID_REPLY) from exc

            # Usage is folded in either way — those tokens were really spent — but a turn that ended
            # on RUN_ERROR stores no memory and emits nothing further: the run is already over.
            memory_history = history
            if self.attachments_in_context:
                retained = context_attachments_message(chat_context.attachments)
                if retained:
                    memory_history = [*history, retained]
            _finalize(ctx, prior, memory_history, message, mapper, self.history_persistence, chat_context)
            if mapper.error is None:
                for event in mapper.finish():
                    native_event_count += 1
                    yield event
                for chunk_id in mapper.unfinished_chunks():
                    logger.warning(
                        "ragbits chunked content %r never completed (conversation=%s) — file dropped",
                        chunk_id,
                        ctx.conversation_id,
                    )
                if mapper.usage:
                    # Keyed by the model name, not v1's backend-tagged id — the agent path's
                    # `usage_by_model` emits it that way and one event must not mean two things.
                    native_event_count += 1
                    yield usage_event({model_of(model_id): entry for model_id, entry in mapper.usage.items()})
                async for event in drain_artifacts(ctx):
                    native_event_count += 1
                    yield event
            native_complete = True
        finally:
            if self.capture_legacy_record:
                scratch["legacy_record"] = {
                    "version": 2,
                    "complete": native_complete,
                    "frames": native_frames,
                    "expected_events": native_event_count + int(native_complete and mapper.error is None),
                    "message": message,
                    "response": mapper.text,
                    "message_id": mapper.message_id,
                    "initial_message_id": (native_context or {}).get("message_id"),
                    "context": native_context,
                    "extra_responses": native_responses,
                    "unfinished_chunk_ids": mapper.unfinished_chunks(),
                    "refused_chunk_ids": sorted(mapper._refused),
                    "refused_chunk_ids_truncated": mapper._refused_capped,
                }
            reset_artifact_sink(token)
        if mapper.error is None:
            yield run_finished(run_input, mapper.confirmations)


def _finalize(
    ctx: TurnContext,
    stored: list[dict],
    base: list[dict],
    message: str,
    mapper: ChatResponseMapper,
    strategy: Any,
    chat_context: ChatContext,
) -> None:
    """Assemble the turn's memory, usage and state from what the interface streamed.

    A ``ChatInterface`` is handed a history and never hands one back — v1's own server appends the
    exchange — so the adapter appends it here. An empty reply still appends the user's message: it
    was asked, and the next turn has to see it.

    ``stored`` is the conversation's memory as loaded; ``base`` is what the interface actually ran
    against, which additionally holds this turn's uploads. They differ only on an upload turn, and
    keeping both is what lets the uploads land in the journal exactly once.

    Usage is recorded first and unconditionally: every early return below is a turn that produced no
    storable memory, not one that spent no tokens.
    """
    ctx.llm_calls = ctx.llm_calls + _llm_calls_from_usage(mapper.usage)
    ctx.usage = _turn_usage(mapper.usage)
    if ctx.llm_calls:
        ctx.provider = ctx.llm_calls[-1]["provider"]
        ctx.model = ctx.llm_calls[-1]["model"]

    if mapper.error is not None:
        # The interface reported a failure mid-stream, so the turn ended on RUN_ERROR. Storing the
        # partial reply would tell the next turn the exchange completed, and committing state or
        # running the export would describe a turn that did not happen — the same outcome an
        # exception escaping chat() already produces. The usage row says so too: without the
        # status it commits as ``ok``, and every failed-turn count reads the failure as a success.
        # A stable code only, as the runtime records for a raised error — never the message.
        ctx.usage["status"] = "error"
        ctx.usage["error"] = "ErrorResponse"
        return

    scratch = ctx.extras.setdefault(EXTENSION_ID, {})
    if mapper.state is not None:
        scratch["new_state"] = mapper.state
    if strategy is not None:
        # Not persistence — an export. The extension's after_commit hook runs it once the turn is
        # actually committed, so it can never describe a turn ragbits itself dropped.
        scratch["export"] = {
            "strategy": strategy,
            "message": message,
            "response": mapper.text,
            "extra_responses": list(mapper.extra_responses),
            "context": chat_context,
            "timestamp": time.time(),
        }

    if mapper.confirmations:
        # Awaiting approval: the reply is v1's text-only stand-in for the tool it did not run, and
        # the question has not really been answered yet. Storing either would make the resume run
        # believe the exchange was complete — see ``confirmations``. State still commits: the
        # interface computed it before it asked.
        return
    if not message and not mapper.text and stored == base:
        return
    history = list(base)
    if message:
        history.append({"role": "user", "content": message})
    if mapper.text:
        history.append({"role": "assistant", "content": mapper.text})
    _store_history(ctx, stored, history)


def _remember_interrupted(
    ctx: TurnContext, stored: list[dict], base: list[dict], message: str, chat_context: ChatContext
) -> None:
    """Memory for a turn the consumer cancelled: the history it ran on plus the user's message.

    Only the user side is appended. Storing the partial reply as an assistant message would tell the
    next turn the exchange completed (the same reason a failed turn stores none), and an application
    that pairs its own per-turn records with the assistant messages in memory — HostApp's tool-trace
    replay aligns on exactly that count — would see one assistant message too many. A resume run's
    interrupted question is left to the frontend's replayed messages, as ``confirmations`` explains.
    """
    if not message:
        return
    history = list(base)
    # Set only under context delivery (``attachments_in_context``); the field is not on v1's model.
    attachments = getattr(chat_context, "attachments", None)
    if attachments:
        retained = context_attachments_message(attachments)
        if retained:
            history.append(retained)
    history.append({"role": "user", "content": message})
    _store_history(ctx, stored, history)


def _store_history(ctx: TurnContext, stored: list[dict], history: list[dict]) -> None:
    """Record ``history`` as the turn's memory, cut as a journal delta against what was loaded.

    The delta is cut against what was STORED, not against what the interface ran on: an uploads
    message sits in the run's base but not in ``stored``, and cutting against the base would drop it.
    """
    full = json.dumps(history).encode()
    kind, payload = journal_delta(stored, history)
    if kind == "entry":
        ctx.memory_outcome = AdapterCut(full=full, entries=(payload,), stamp=_STAMP)
    else:  # pragma: no cover - history is append-only here, so the prefix cannot diverge
        ctx.memory_outcome = Rewritten(full=full, stamp=_STAMP)


def _llm_calls_from_usage(usage: dict[str, dict[str, Any]]) -> list[dict]:
    """v1 reports usage already aggregated per model, so one ``llm_calls`` row per model is the
    finest split available — ``n_requests`` records how many calls it stands for.

    The keys are ``LLM.get_model_id()`` values, i.e. backend-tagged (``litellm:openai/gpt-4o-mini``);
    :func:`~.usage.model_of` / :func:`~.usage.provider_of` split them into the provider and model
    the pricing registry and the cost aggregates key on. Same normalisation as the agent path —
    the two must not disagree about what a model is called, nor about carrying v1's own cost
    figure as ``reported_cost_usd`` (ADR 0124).
    """
    return [
        {
            "provider": provider_of(model_id),
            "model": model_of(model_id),
            "input_tokens": entry.get("prompt_tokens", 0),
            "output_tokens": entry.get("completion_tokens", 0),
            "reported_cost_usd": entry.get("estimated_cost"),
            "raw": {**entry, "model_id": model_id},
        }
        for model_id, entry in usage.items()
    ]


def _turn_usage(usage: dict[str, dict[str, Any]]) -> dict:
    return {
        "input_tokens": sum(e.get("prompt_tokens", 0) for e in usage.values()),
        "output_tokens": sum(e.get("completion_tokens", 0) for e in usage.values()),
        "total_tokens": sum(e.get("total_tokens", 0) for e in usage.values()),
        "requests": sum(e.get("n_requests", 0) for e in usage.values()),
        "estimated_cost": sum(e.get("estimated_cost", 0.0) for e in usage.values()),
    }


def _chat_context(ctx: TurnContext, scratch: dict, approvals: list[dict]) -> ChatContext:
    """The turn's ``ChatContext``, filled the way v1's own client fills it.

    ``user_settings`` and ``timezone`` are not decoration: a v1 app reads its settings form off the
    context (``ChatContext`` is ``extra="allow"``), and an app that answers "what's on my calendar
    today" needs the timezone.

    They reach us differently, though, and that difference is the whole of the server-declared settings form. The
    timezone is the client's alone. The settings are ``settings_for(ctx)``: whatever this user saved
    through the ``rb2-settings`` panel, overlaid with anything the client forwarded — because on
    v2 the values live server-side, where v1 kept them in the browser and resent them per request.
    An interface reading ``context.user_settings`` therefore keeps working unchanged, which is the
    point.

    A bad timezone costs the turn its timezone, not the turn.
    """
    forwarded = ctx.run_input.forwarded_props if isinstance(ctx.run_input.forwarded_props, dict) else {}
    timezone = forwarded.get("timezone")
    fields: dict[str, Any] = {
        "conversation_id": ctx.conversation_id,
        "message_id": new_id(),
        "session_id": ctx.principal.application_session_id if ctx.principal else None,
        "state": dict(scratch.get("state") or {}),
        "user": _user_of(ctx),
        "tool_confirmations": approvals or None,
        "user_settings": settings_for(ctx),
        "permission_scopes": _scopes_of(ctx),
    }
    if timezone:
        try:
            return ChatContext(**fields, timezone=timezone)
        except ValidationError:
            logger.warning("ignoring invalid timezone %r sent by the client", timezone)
    return ChatContext(**fields)


#: The ``ctx.extras`` slot ``rb2-permissions``' turn hook fills; read by key so the adapter does
#: not import an extension that may not be installed.
PERMISSIONS_EXTRA_KEY = "permissions"


def _scopes_of(ctx: TurnContext) -> list[str] | None:
    """The scopes the permissions extension published for this turn, or ``None`` when it did not
    run — the extension is not installed, not in this agent's roster, or its read failed.

    Surfaced on the ``ChatContext`` as ``permission_scopes`` so a v1 app can narrow the tools it
    offers with ``rb2.permissions.permitted_tools`` and have a console grant or deny take effect
    on the next turn. ``None`` and ``[]`` are kept apart on purpose: an app that wants to keep its
    own authorization as the fallback can tell "no extension" from "no scopes".
    """
    slot = ctx.extras.get(PERMISSIONS_EXTRA_KEY)
    scopes = slot.get("scopes") if isinstance(slot, dict) else None
    if not isinstance(scopes, list):
        return None
    return sorted(s for s in scopes if isinstance(s, str))


def _user_of(ctx: TurnContext) -> User | None:
    """The authenticated principal as v1's ``User``, so a v1 app's own authorization still works.

    ``roles`` contains only the project's administrator-assigned roles. Identity-provider groups
    remain available in ``metadata["groups"]``, but never become authorization roles through this
    compatibility boundary (ADR 0073). A ported app that used ``roles`` for group segmentation must
    read that metadata field instead.

    ``metadata["groups"]`` is set even when empty, so an app can tell "ragbits filled this in and the
    user has no groups" apart from "nothing filled this in".
    """
    principal = ctx.principal
    if principal is None or not principal.user_id:
        return None
    groups = list(principal.groups)
    return User(
        user_id=principal.user_id,
        username=principal.email or principal.user_id,
        email=principal.email,
        roles=list(principal.roles),
        metadata={"groups": list(groups)},
    )


def _dump(model: Any) -> dict:
    """A JSON-safe dict for a pydantic content model (v1 content types are all BaseModels)."""
    return json.loads(model.model_dump_json())


def serve_chat_interface(
    app: Any,
    interface: type[ChatInterface] | ChatInterface,
    *,
    name: str = "chat",
    attachments_in_context: bool = False,
    bridge_settings_and_feedback: bool = True,
) -> Any:
    """Register a v1 ``ChatInterface`` on a ragbits app and mirror its declarative UI config.

    Accepts the class (instantiated here, as v1's own server does) or a ready instance. Returns the
    adapter so a caller can hold on to the interface.

    ``attachments_in_context`` says how uploads reach the interface (ADR 0101): appended to the
    history as an ``image_url``-shaped user message (the default, readable by any v1 app), or put on
    ``ChatContext.attachments`` in v1's browser shape for an app whose ``chat`` reads them there.

    Set ``bridge_settings_and_feedback=False`` when the application supplies its own settings
    and feedback factories. The default keeps the v1 form, rating configuration and rating sink.

    What carries over: ``ui_customization``'s welcome message, starter questions and header title,
    onto the web channel the main file added before this call (ADR 0168 — without one they are not
    served, and a warning says so); ``feedback_config`` and ``save_feedback``, bridged onto the
    ``rb2-feedback`` extension; and
    ``history_persistence``, run as a post-commit **export** rather than a second source of truth
    (see ``state._StateHooks.after_commit``).
    """
    instance = interface() if isinstance(interface, type) else interface
    adapter = RagbitsChatAdapter(interface=instance, sdk=name, attachments_in_context=attachments_in_context)

    # v1's own `with_chat_metadata` wrapper calls save_interaction in a `finally` — before anything
    # is committed, and even for a turn ragbits then refuses to store. Taking the strategy off the
    # instance is what stops it running twice: the adapter stages it and the `ragbits_chat`
    # extension runs it post-commit instead. Done once, at mount, so no turn ever
    # races the attribute.
    adapter.history_persistence = instance.history_persistence
    instance.history_persistence = None

    if bridge_settings_and_feedback:
        _bridge_feedback(app, instance)
        _bridge_user_settings(app, instance)
    _warn_if_upload_handler_cannot_be_cancelled(instance)

    # v1 derives `supports_upload` from exactly this (`RagbitsAPI.config`), and ragbits's composer
    # hides the attach button unless the app opts in — so an interface that declares an
    # upload_handler would otherwise lose file upload entirely on v2, silently.
    if instance.upload_handler is not None:
        app.set_uploads(True)

    customization = instance.ui_customization
    web = app.channels().get("web")
    if customization is not None and not isinstance(web, WebChannel):
        # The web channel's UI payload (ADR 0168) is what v1's `ui_customization` described, and a
        # channel is only there when the main file adds it — before this call, so it is configured.
        logger.warning(
            "serve_chat_interface(%r): the interface's ui_customization is not served — no web channel "
            "was added; call app.add_channel(WebChannel()) before serve_chat_interface",
            name,
        )
    elif customization is not None:
        title = customization.header.title if customization.header else None
        if title:
            # The chat header, not only the empty state. Left unset, `UIConfig.to_payload` derives a
            # title from the name the launcher serves this agent under — which would overwrite the
            # one the ported interface explicitly declared.
            web.set_title(title)
        if title or customization.welcome_message:
            web.set_welcome(title=title, message=customization.welcome_message)
        if customization.starter_questions:
            web.set_conversation_starters(list(customization.starter_questions))

    # A ChatInterface is not an agent *function*, so the already-built adapter rides the
    # registration's ``fn`` slot and ``build_adapter`` below hands it straight back. Registering
    # through ``app.agent`` rather than touching the registry keeps the duplicate-name check and
    # the framework -> entry-point resolution exactly as they are for every other framework.
    app.agent(name=name, framework="ragbits_chat")(adapter)
    return adapter


def _bridge_feedback(app: Any, instance: ChatInterface) -> None:
    """Mirror the interface's ``feedback_config`` onto rb2-feedback, and route ratings back to it.

    The two config shapes already line up — v1's ``like_enabled``/``like_form`` (a JSON Schema)
    against rb2-feedback's ``{"like": {"enabled", "form"}}`` — so this is a rename, not a
    translation. rb2-feedback stays the store of record; ``save_feedback`` is *notified*, so a v1
    app's own analytics keep receiving what they did on v1.

    ``FeedbackType`` is v1's own enum: a thumbs up is ``LIKE``, a thumbs down ``DISLIKE``, and the
    reason/comment ride the payload dict v1 already accepts.

    **Only an interface that actually configured feedback overrides ragbits's defaults.** The two
    defaults point opposite ways — v1's ``FeedbackConfig`` starts with both thumbs *off*, rb2-feedback
    with both *on* — and ``register``'s config is merged per top-level key, so mirroring
    unconditionally would replace ``like``/``dislike`` wholesale and silently strip the ratings UI
    from every v1 app that never mentioned feedback. Silence means "no opinion", so ragbits's defaults
    stand; an interface that set ``feedback_config`` gets its exact config, off included.

    Equality against a fresh ``FeedbackConfig()`` is the only available signal: v1 declares a custom
    ``__init__`` that forwards every field to ``super().__init__``, so ``model_fields_set`` is always
    full and cannot distinguish an explicit default from an unset one. An interface that writes
    ``feedback_config = FeedbackConfig()`` to mean "both off" therefore reads as silence — the same
    thing it meant on v1, where that config rendered no thumbs either.

    The sink is registered either way: ``save_feedback`` should hear about a rating however the
    thumbs came to be enabled.

    rb2-feedback is optional (the ``chat`` extra). Without it the app still serves — it just has
    no ratings feature for the bridge to hook onto, which is a missing *feature*, not a reason to
    refuse to start.
    """
    from ragbits.chat.interface.forms import FeedbackConfig
    from ragbits.chat.interface.types import FeedbackType

    try:
        # The non-warning registration: `register` is deprecated for applications (ADR 0258), while
        # this bridge still registers on the application's behalf (ADR 0131).
        from rb2.feedback import _register as register
    except ImportError:
        logger.info(
            "rb2-feedback is not installed, so %r's feedback_config/save_feedback are not bridged "
            "(install rb2-adapters-ragbits[chat])",
            type(instance).__name__,
        )
        return

    config = instance.feedback_config

    async def sink(request: Any, principal: Any) -> None:
        await instance.save_feedback(
            message_id=request.message_id,
            feedback=FeedbackType.LIKE if request.rating == "up" else FeedbackType.DISLIKE,
            payload={"category": request.category, "comment": request.comment},
        )

    override = (
        None
        if config == FeedbackConfig()
        else {
            "like": {"enabled": config.like_enabled, "form": config.like_form},
            "dislike": {"enabled": config.dislike_enabled, "form": config.dislike_form},
        }
    )
    register(app, sink=sink, config=override)


def _warn_if_upload_handler_cannot_be_cancelled(instance: ChatInterface) -> None:
    """Say once, at boot, that a synchronous ``upload_handler`` outlives a cancelled run.

    Cancelling an ``await asyncio.to_thread(...)`` abandons the *await*, not the thread: the handler
    keeps running to completion, so its side effects — an index write, an upload to a bucket — land
    after the user stopped the run or closed the tab. There is no cancellable boundary for arbitrary
    synchronous Python; the only real fix is an ``async def`` handler, which is what v1's own
    docstring asks for ("*Optional async callback*").

    A warning rather than a refusal, and this is a deliberate disagreement with rejecting them
    outright: v1 *types* the hook ``Callable[[UploadFile], Any]``, so a sync handler is legal there
    and apps ship with one. Refusing to boot would turn a real, documented v1 application into one
    this adapter cannot serve — which is the opposite of the adapter's purpose. Naming the limit at
    boot leaves the operator able to see it and the app able to run.

    Once at boot, not per turn: an app has exactly one handler, and repeating this per upload would
    be noise on every turn forever (the discipline ``tools._warn_about_skipped`` already follows).
    """
    handler = instance.upload_handler
    if handler is None or inspect.iscoroutinefunction(handler):
        return
    logger.warning(
        "%s.upload_handler is a synchronous callable, so it runs on a worker thread that CANNOT be "
        "cancelled: if a run is stopped or the client disconnects mid-upload, the handler still runs "
        "to completion and its side effects still land. Make it `async def` (what v1 documents) to "
        "get cancellation.",
        type(instance).__name__,
    )


def _bridge_user_settings(app: Any, instance: ChatInterface) -> None:
    """Mirror the interface's ``user_settings.form`` onto the ``rb2-settings`` extension.

    v1 declares a settings form as a JSON Schema (``UserSettings(form=SomeModel)`` runs
    ``model_json_schema()`` for you) and its client renders it, sending the values back on every
    request. ragbits keeps that state server-side instead, so the *declaration* is what has to cross:
    the panel, the storage and the per-turn delivery are the extension's, and the values arrive back
    at ``ChatContext.user_settings`` through :func:`settings_for` — the same attribute a v1 app
    already reads, unchanged.

    Only an interface that actually declared a form registers one, for the same reason the feedback
    bridge learned: ``UserSettings()`` with no form is silence, not an instruction to turn a feature
    on.

    rb2-settings is optional (the ``chat`` extra). Without it the app still serves — it just has
    no panel to render the form, which is a missing *feature*, not a reason to refuse to start.
    """
    form = getattr(instance.user_settings, "form", None)
    if form is None:
        return

    try:
        # The non-warning registration, as for the feedback bridge above (ADR 0258).
        from rb2.settings import _register as register
    except ImportError:
        logger.info(
            "rb2-settings is not installed, so %r's user_settings form is not served "
            "(install rb2-adapters-ragbits[chat])",
            type(instance).__name__,
        )
        return

    register(app, form=form)


def build_adapter(registration: Any) -> RagbitsChatAdapter:
    """The hook ``rb2.core.registration`` resolves for ``framework="ragbits_chat"``."""
    return registration.fn
