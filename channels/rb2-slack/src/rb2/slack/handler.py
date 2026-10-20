"""What happens to one message a person addressed to the bot — off the request, on the channel's task.

The order is the order of cost and of consent. First, is this even ours (a reply inside a channel
thread the bot was never named in is not)? Then who is speaking — the runtime resolves the Slack
user through the identity seam and the channel vouches for nothing (ADR 0174); a person nobody
linked is told how to link, a deactivated one is told so, and both are told *in the thread*, because
that is where they spoke. Then the administrator's half: the account link's connection scope
(``connections:slack``, ADR 0143), checked on every message so a revocation lands on the next one.
Then the thread: a Slack thread is one conversation, owned by whoever started it; a second linked
person replying in it writes as the starter does — a write share granted on the owner's behalf,
because starting a thread in a shared Slack space is the consent, and whatever the person already had
(nothing, a ``read`` from the owner, a read-only org link) is raised to write. That is a reply grant,
so it is made only where the application lets owners grant replies (``shares(allow_reply_grants=
True)``, ADR 0152); elsewhere only the starter continues the thread. The per-user turn cap is charged
last, only for a message that is actually about to run, and given back when the runtime does not
admit the turn (busy, closing). Then the turn — a ``RunAgentInput`` to ``runtime.run_turn``, stamped
``slack`` (ADR 0171) — and the reply rendered as Slack's stream (``chat.startStream`` …) or, where
that is not on offer, as one Block Kit message; an answer too long for Slack is a lead plus the whole
as a file in the thread (ADR 0178).

Every refusal is a sentence a person can act on, in the thread. Nothing here quotes a secret or an
internal id; a failed turn's error text is the runtime's own, the same the web UI shows.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from ag_ui.core import CustomEvent, EventType, ResumeEntry, RunAgentInput, RunErrorEvent, TextInputContent, UserMessage
from rb2.core.config import turns_per_hour
from rb2.core.events import new_id
from rb2.core.identity import Absent, Rejected, Resolved
from rb2.core.limits import FixedWindowLimit
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime, ConversationBusy, RuntimeClosing, TurnHandle
from rb2.core.store import Permission

from .account_link import PROVIDER, slack_subject
from .attachments import read_files, skipped_note
from .blocks import MarkdownConverter
from .client import SlackApiUnsupported, SlackClient
from .config import DEFAULT_LONG_ANSWER_CHARS, SlackSettings, project_url
from .events import InboundMessage
from .interactions import (
    CONFIRM,
    CONFIRM_PROMPT,
    CONFIRMATION_EXPIRED,
    CONFIRMED,
    DECLINED,
    DELETE_PROMPT,
    MEMORY,
    MEMORY_DISMISSED,
    MEMORY_EXPIRED,
    MEMORY_PROMPT,
    MEMORY_REFUSED,
    MEMORY_SAVED,
    NOT_THE_ASKER,
    clicker,
    confirmation_control,
    confirmation_summary,
    delete_control,
    delete_value,
    memory_control,
    memory_summary,
    respond,
)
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
from .memory import PROPOSED_EVENT, SAVED_EVENT
from .memory import accept as accept_memories
from .store import EXTENSION_ID, Pending, Thread, ThreadStore
from .store import NOT_YOURS as STORE_NOT_YOURS

logger = logging.getLogger("serve")

# --- what the bot says ------------------------------------------------------------------------------

NOT_LINKED = (
    "To talk to this agent from Slack, sign in at {project_url} and link your Slack account in the "
    "connections panel — then write to me again."
)
DEACTIVATED = "Your access to this project has been deactivated — contact your IT team."
NOT_GRANTED = "An administrator has not granted you access to this agent from Slack."
UNAVAILABLE = "I can't check who you are right now — try again in a moment."
TOO_MANY = "Too many messages in the last hour — try again later."
OTHER_TENANT = "This thread belongs to a different organisation, so I can't continue it for you."
NOT_YOURS = "Only the person who started this thread can continue it here."
ATTACHMENTS_SKIPPED = "This agent doesn't read attachments — answering the text only."
ATTACHMENTS_ONLY = "This agent doesn't read attachments — write your question as text."
ATTACHMENTS_UNREADABLE = "I couldn't read any of the attached files — write your question as text."
BUSY = "Someone is replying in this thread right now — try again in a moment."
RESTARTING = "The server is restarting — send your message again in a moment."
INTERNAL = "Something went wrong while running the agent."
NO_REPLY = "The agent finished without a reply."
NOT_FOUND = "You don't have access to this conversation."

#: Slack's ``chat.postMessage`` ``text`` is capped at 4 000 characters; a long fallback is several.
_POST_CHUNK = 3_900
_ELLIPSIS = "…"
#: An over-long stream stops this far short of the limit, leaving room for its closing note.
_STREAM_TAIL_ROOM = 200
_MIN_STREAM_LEAD = 500
#: Streaming methods are Tier-2 rate limited (~20/min) — appends are coalesced to about one a second.
_APPEND_INTERVAL_S = 1.0
_THINKING = "is thinking…"


class MessageHandler:
    """The channel's default handler: one instance per channel, holding the per-user turn cap (the
    same ``RAGBITS_TURNS_PER_HOUR`` window the web channel enforces — a Slack message is a turn too).

    It also resumes a turn that stopped for a tool confirmation, when the asker clicks Confirm or
    Cancel (:meth:`resume`) — a resume is a turn of its own, held to every check a message is."""

    def __init__(
        self, *, turn_cap: FixedWindowLimit | None = None, append_interval_s: float = _APPEND_INTERVAL_S
    ) -> None:
        self._turn_cap = turn_cap or FixedWindowLimit(turns_per_hour)
        self._append_interval_s = append_interval_s

    async def __call__(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
    ) -> None:
        reply = _Replier(client, msg)

        # Is this ours? In a channel the bot hears everything; it answers what named it, and replies
        # inside threads it already owns. A reply in someone else's thread is not addressed to us.
        known = await store.get_thread(msg.team_id, msg.channel_id, msg.thread_ts)
        if known is None and not msg.is_direct and not msg.is_mention:
            return

        principal = await _who(runtime, settings, msg, reply)
        if principal is None:
            return
        if msg.has_files and not settings.uploads:
            # The application takes no uploads (`RagbitsApp.set_uploads`): say so rather than answer as
            # if the files were read.
            if not msg.text:
                await reply(ATTACHMENTS_ONLY)
                return
            await reply(ATTACHMENTS_SKIPPED)

        # The thread is the conversation; whoever started it owns it. The row is written before
        # the turn is admitted: a first message refused as BUSY or INTERNAL leaves a thread row with
        # no conversation behind it yet — the next message reuses the row and the conversation
        # catches up, so nothing is lost, only a row briefly ahead of its conversation.
        thread, _created = await store.get_or_create_thread(
            msg.team_id,
            msg.channel_id,
            msg.thread_ts,
            tenant_id=principal.tenant_key,
            owner_user_id=principal.user_id,
        )
        if thread.tenant_id != principal.tenant_key:
            await reply(OTHER_TENANT)
            return
        if thread.owner_user_id != principal.user_id:
            # A linked person replying in the thread writes as the starter does — the thread is the
            # consent. Whatever they already hold (nothing, a `read` the owner set, a read-only org
            # link) is raised to write through rb2-shares. Asked cheaply first: the one access
            # decision is a point read, not the whole replay `read_conversation` would build.
            permission = await asyncio.to_thread(
                runtime.access.permission, runtime.db, principal, thread.conversation_id, is_owner=False
            )
            if not permission.can_write and not await _grant_write(runtime, thread, principal):
                await reply(NOT_YOURS)
                return

        # Charged last, for a message that is about to run: a refusal above costs nobody a turn, and
        # one the runtime refuses below (busy, closing, a failed start) is given back.
        cap_key = _cap_key(principal)
        if self._turn_cap.check(cap_key):
            await reply(TOO_MANY)
            return

        parts: list = []
        notice = ""
        if msg.has_files and settings.uploads:
            # Downloaded with the token current now, judged against the caps the gate holds; what
            # cannot be taken is named under the answer rather than refusing the message.
            parts, skipped = await read_files(msg.files, client, runtime.upload_limits)
            notice = skipped_note(skipped)
            if not parts and not msg.text:
                self._turn_cap.refund(cap_key)
                await reply(ATTACHMENTS_UNREADABLE + notice)
                return
        content: str | list = msg.text
        if parts:
            content = ([TextInputContent(text=msg.text)] if msg.text else []) + parts
        run_input = RunAgentInput(
            thread_id=thread.conversation_id,
            run_id=new_id(),
            state={},
            messages=[UserMessage(id=new_id(), role="user", content=content)],
            tools=[],
            context=[],
            forwarded_props=_forwarded(
                settings,
                team_id=msg.team_id,
                channel_id=msg.channel_id,
                channel_type=msg.channel_type,
                user_id=msg.user_id,
                thread_ts=msg.thread_ts,
                ts=msg.ts,
            ),
        )
        await self._run(runtime, store, client, settings, msg, principal, run_input, notice=notice)

    async def resume(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        payload: dict,
        action: dict,
        *,
        approved: bool,
    ) -> None:
        """The asker answered a tool confirmation: claim the button once, and resume the turn with
        the decision — the same ``resume`` entries the web UI sends (``{"approved": …}``, ADR 0005),
        so Cancel is a rejection the agent hears, not a silence."""
        response_url = str(payload.get("response_url") or "")
        slack_user = clicker(payload) or ""
        pending = await store.claim_pending(str(action.get("value") or ""), kind=CONFIRM, slack_user=slack_user)
        if pending is None:
            await respond(client, response_url, CONFIRMATION_EXPIRED)
            return
        if pending == STORE_NOT_YOURS:
            await respond(client, response_url, NOT_THE_ASKER, replace_original=False)
            return
        assert isinstance(pending, Pending)
        await respond(client, response_url, CONFIRMED if approved else DECLINED)
        msg = _message_of(pending)
        reply = _Replier(client, msg)
        # Who clicks is asked again, as a message is: an unlinked or revoked person since the turn
        # stopped cannot confirm it now, and nobody but the asker's principal resumes it.
        principal = await _who(runtime, settings, msg, reply)
        if principal is None:
            return
        if (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await reply(NOT_THE_ASKER)
            return
        if self._turn_cap.check(_cap_key(principal)):
            await reply(TOO_MANY)
            return
        run_input = RunAgentInput(
            thread_id=pending.conversation_id,
            run_id=new_id(),
            state={},
            # The asker's question rides along: an adapter whose interrupted turn stored no memory
            # (ragbits) reads it off the replay, as it does the web UI's.
            messages=[UserMessage(id=new_id(), role="user", content=pending.user_text)],
            tools=[],
            context=[],
            forwarded_props=_forwarded(
                settings,
                team_id=pending.team_id,
                channel_id=pending.channel_id,
                channel_type=pending.channel_type,
                user_id=pending.slack_user,
                thread_ts=pending.thread_ts,
                ts=None,
            ),
            resume=[
                ResumeEntry(interrupt_id=interrupt_id, status="resolved", payload={"approved": approved})
                for interrupt_id in pending.data.get("interrupts", [])
            ],
        )
        await self._run(runtime, store, client, settings, msg, principal, run_input, user_text=pending.user_text)

    async def _run(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        principal: Principal,
        run_input: RunAgentInput,
        *,
        notice: str = "",
        user_text: str | None = None,
    ) -> None:
        """Start the turn (the cap already charged; given back when the runtime refuses it), render
        it, and offer what follows the answer."""
        reply = _Replier(client, msg)
        cap_key = _cap_key(principal)
        try:
            handle = await runtime.run_turn(principal, run_input, channel=EXTENSION_ID)
        except ConversationBusy:
            self._turn_cap.refund(cap_key)
            await reply(BUSY)
            return
        except RuntimeClosing:
            # A shutdown refusing the turn, not a failure of it: nothing to log, a reason to resend.
            self._turn_cap.refund(cap_key)
            await reply(RESTARTING)
            return
        except Exception:
            self._turn_cap.refund(cap_key)
            logger.exception("Slack: the turn could not start (conversation=%s)", run_input.thread_id)
            await reply(INTERNAL)
            return
        renderer = _Renderer(
            client,
            msg,
            principal,
            append_interval_s=self._append_interval_s,
            long_answer_chars=settings.long_answer_chars,
            notice=notice,
        )
        await renderer.render(handle)
        turn = _Turn(principal, run_input.thread_id, msg.text if user_text is None else user_text)
        await self._after_answer(store, client, settings, msg, turn, renderer)

    async def _after_answer(
        self,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        renderer: _Renderer,
    ) -> None:
        """What follows the answer, for the asker alone (ADR 0178): Confirm / Cancel when the turn
        stopped for a tool, otherwise — in a shared channel — a button to delete the answer.
        Best-effort — a control that fails to post never touches the answer."""
        if renderer.interrupts:
            await self._ask_to_confirm(store, client, settings, msg, turn, renderer.interrupts)
            return
        if not (msg.is_direct or renderer.failed or renderer.answer_ts is None or not settings.offer_delete):
            value = delete_value(settings.signing_secret, msg.channel_id, renderer.answer_ts, msg.user_id)
            await _ephemeral(client, msg, DELETE_PROMPT, delete_control(value))
        # After the answer, never before it, and to the asker alone (ADR 0179).
        if renderer.memory_proposals:
            pending = _pending(MEMORY, msg, turn, {"candidates": renderer.memory_proposals})
            token = await store.put_pending(pending, ttl=timedelta(seconds=settings.pending_ttl_s))
            contents = [str(c.get("content") or "") for c in renderer.memory_proposals]
            await _ephemeral(client, msg, MEMORY_PROMPT, memory_control(token, contents))
        elif renderer.memories_saved:
            await _ephemeral(client, msg, MEMORY_SAVED, _section(memory_summary(MEMORY_SAVED, renderer.memories_saved)))

    async def _ask_to_confirm(
        self,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        interrupts: list,
    ) -> None:
        """The turn stopped for the asker's confirmation: say so in the thread — where everyone sees
        what is pending — and give the asker alone the buttons, whose value is a token for the
        interrupts kept in the channel's store (claimed once, expiring)."""
        pending = _pending(CONFIRM, msg, turn, {"interrupts": [interrupt.id for interrupt in interrupts]})
        token = await store.put_pending(pending, ttl=timedelta(seconds=settings.pending_ttl_s))
        await _Replier(client, msg)(confirmation_summary(interrupts))
        await _ephemeral(client, msg, CONFIRM_PROMPT, confirmation_control(token))

    async def remember(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        payload: dict,
        action: dict,
        *,
        accepted: bool,
    ) -> None:
        """The asker answered a memory proposal: claim it once; on *Remember this* store it through
        rb2-memory as the person the turn ran as — asked for again, as a message is — and say what
        actually landed (an entry can still be refused on the way in)."""
        response_url = str(payload.get("response_url") or "")
        pending = await store.claim_pending(
            str(action.get("value") or ""), kind=MEMORY, slack_user=clicker(payload) or ""
        )
        if pending is None:
            await respond(client, response_url, MEMORY_EXPIRED)
            return
        if pending == STORE_NOT_YOURS:
            await respond(client, response_url, NOT_THE_ASKER, replace_original=False)
            return
        assert isinstance(pending, Pending)
        if not accepted:
            await respond(client, response_url, MEMORY_DISMISSED)
            return
        principal = await _who(runtime, settings, _message_of(pending), _Replier(client, _message_of(pending)))
        if principal is None or (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await respond(client, response_url, MEMORY_REFUSED)
            return
        try:
            saved = await accept_memories(runtime, pending)
        except Exception:
            logger.exception("Slack: storing accepted memories failed")
            saved = None
        if not saved:
            await respond(client, response_url, MEMORY_REFUSED)
            return
        await respond(client, response_url, memory_summary(MEMORY_SAVED, saved))


def _forwarded(  # noqa: PLR0913 — where a Slack turn happened, field by field
    settings: SlackSettings,
    *,
    team_id: str,
    channel_id: str,
    channel_type: str | None,
    user_id: str,
    thread_ts: str,
    ts: str | None,
) -> dict:
    """A Slack turn's ``forwardedProps``: the pinned agent, and where in Slack the turn happened —
    for an agent whose tools act on that conversation (post to it, read its thread). ``ts`` is the
    message being answered, ``None`` on a confirmation resume; ``thread_ts`` equals it when the
    message started the thread."""
    slack = {
        "team_id": team_id,
        "channel_id": channel_id,
        "channel_type": channel_type,
        "user_id": user_id,
        "thread_ts": thread_ts,
        "ts": ts,
    }
    return {"agent": settings.agent, "slack": slack} if settings.agent else {"slack": slack}


def _pending(kind: str, msg: InboundMessage, turn: _Turn, data: dict) -> Pending:
    return Pending(
        kind=kind,
        team_id=msg.team_id,
        channel_id=msg.channel_id,
        channel_type=msg.channel_type,
        thread_ts=msg.thread_ts,
        slack_user=msg.user_id,
        tenant_id=turn.principal.tenant_key,
        user_id=turn.principal.user_id,
        conversation_id=turn.conversation_id,
        user_text=turn.user_text,
        data=data,
    )


def _section(text: str) -> list[dict]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


@dataclass(frozen=True)
class _Turn:
    """Who a turn ran as, in which conversation, on which words — what a button after it needs."""

    principal: Principal
    conversation_id: str
    user_text: str


def _cap_key(principal: Principal) -> str:
    return f"{principal.tenant_key}:{principal.user_id}"


def _message_of(pending: Pending) -> InboundMessage:
    """The message a button's click continues — the thread it was offered in, by its asker."""
    return InboundMessage(
        team_id=pending.team_id,
        channel_id=pending.channel_id,
        channel_type=pending.channel_type,
        user_id=pending.slack_user,
        ts=pending.thread_ts,
        thread_ts=pending.thread_ts,
        text=pending.user_text,
        is_mention=False,
    )


async def _who(
    runtime: AgentRuntime, settings: SlackSettings, msg: InboundMessage, reply: _Replier
) -> Principal | None:
    """Who is speaking (ADR 0174) — the seam answers, the channel vouches for nothing — and whether
    the administrator lets them in from Slack (ADR 0143). ``None`` after telling them why not."""
    outcome = await runtime.principal_for_identity(PROVIDER, slack_subject(msg.team_id, msg.user_id))
    match outcome:
        case Resolved(principal=principal):
            pass
        case Absent():
            await reply(NOT_LINKED.format(project_url=project_url()))
            return None
        case Rejected(status_code=403):
            await reply(DEACTIVATED)
            return None
        case Rejected(detail=detail):
            logger.warning("Slack: identity unavailable for %s: %s", msg.user_id, detail)
            await reply(UNAVAILABLE)
            return None
        case _:
            return None
    # The administrator's half (ADR 0143): the link's connection scope gates every message, not
    # just the link, and it fails closed — no scope source installed holds nothing. The no-auth
    # hatch's principal is not an account and holds nothing by construction, so there is nothing
    # for the gate to read there — local dev behaves as it does in the web UI.
    if settings.required_scope and not principal.anonymous:
        held = await runtime.held_scopes(principal)
        if held is None or settings.required_scope not in held:
            await reply(NOT_GRANTED)
            return None
    return principal


async def _grant_write(runtime: AgentRuntime, thread: Thread, principal: Principal) -> bool:
    """A write share for ``principal`` on the thread's conversation, granted on the owner's behalf —
    through rb2-shares, the one access contributor (ADR 0059). Soft dependency: a server without
    it has no way to widen a conversation, so only the starter may continue.

    A write share is a reply grant, and whether owners may make one is the application's policy, not
    the channel's: with ``allow_reply_grants`` off (the default, ADR 0152) — or sharing switched off
    by a feature flag (ADR 0166) — the access decision caps every non-owner at ``read``, so nothing
    is granted and only the starter continues. Read from the feature payload sharing publishes.

    ``create_share`` is a synchronous write transaction; it runs on a worker thread, never inside
    another transaction (CLAUDE.md)."""
    if "shares" not in runtime.extensions:
        return False
    sharing = (await runtime.current_feature_config()).get("shares") or {}
    if not sharing.get("allow_reply_grants"):
        return False
    try:
        from rb2.shares.store import ConversationShareStore
    except ImportError:  # pragma: no cover — declared but not importable is a broken install
        return False
    return await asyncio.to_thread(
        ConversationShareStore(runtime.db).create_share,
        thread.tenant_id,
        thread.conversation_id,
        principal.user_id,
        thread.owner_user_id,
        Permission.WRITE,
    )


async def _ephemeral(client: SlackClient, msg: InboundMessage, text: str, blocks: list[dict]) -> None:
    try:
        await client.post_ephemeral(
            channel=msg.channel_id, user=msg.user_id, thread_ts=msg.thread_ts, text=text, blocks=blocks
        )
    except Exception:
        logger.warning("Slack: could not post a control to %s in %s", msg.user_id, msg.channel_id, exc_info=True)


class _Replier:
    """One in-thread reply — the same place for an answer and for a refusal (the user's decision)."""

    def __init__(self, client: SlackClient, msg: InboundMessage) -> None:
        self._client, self._msg = client, msg

    async def __call__(self, text: str) -> None:
        try:
            await self._client.post_message(channel=self._msg.channel_id, thread_ts=self._msg.thread_ts, text=text)
        except Exception:
            logger.exception("Slack: could not post in %s", self._msg.channel_id)


class _Renderer:
    """Typed AG-UI events → one Slack reply in the thread.

    Text deltas stream through ``chat.startStream`` / ``appendStream`` / ``stopStream``, coalesced to
    about one append a second; a tool call becomes a status line; ``RUN_ERROR`` becomes the reply's
    last paragraph. The stream's ``markdown_text`` is Markdown, so a streamed answer is sent as the
    agent wrote it. Where the stream methods are refused (an older workspace, a channel type without
    them) everything is buffered and posted once — as Block Kit (``blocks.py``), so headings, links
    and tables render rather than show their Markdown.

    An answer longer than ``long_answer_chars`` streams up to a line boundary near the limit and
    stops there; the whole answer is uploaded into the thread as a ``.md`` file and the stream ends
    with a note pointing at it — or, when the upload is refused, a note that the answer was cut
    (``long_answer.py``, ADR 0178). Whatever happens, the turn handle is cancelled on the way out — a
    reply nobody can deliver must not keep the agent running (ADR 0013).
    """

    def __init__(
        self,
        client: SlackClient,
        msg: InboundMessage,
        principal: Principal,
        *,
        append_interval_s: float,
        long_answer_chars: int = DEFAULT_LONG_ANSWER_CHARS,
        notice: str = "",
    ) -> None:
        self._client, self._msg, self._principal = client, msg, principal
        self._interval = append_interval_s
        self._limit = long_answer_chars
        # Room left after the streamed lead for the closing fence, the ellipsis and the note.
        self._lead_budget = max(_MIN_STREAM_LEAD, long_answer_chars - _STREAM_TAIL_ROOM)
        self._notice = notice
        self._stream_ts: str | None = None
        self._streaming = True  # until Slack says otherwise
        self._frozen = False  # the stream reached the long-answer limit; the rest goes in the file
        self._sent = ""  # what the stream already carries
        self._text = ""  # everything the turn produced
        self._last_flush = 0.0
        #: The ``ts`` of the message the answer is in — the stream's, or the first one posted.
        self.answer_ts: str | None = None
        #: The turn ended in ``RUN_ERROR``, or the rendering broke.
        self.failed = False
        #: The interrupts of an ``interrupt`` outcome — the turn stopped for the asker's answer.
        self.interrupts: list = []
        #: What rb2-memory proposed to remember (``memory.proposed``), as candidate payloads, and
        #: what it stored directly (``memory.saved``), by content.
        self.memory_proposals: list[dict] = []
        self.memories_saved: list[str] = []

    async def render(self, handle: TurnHandle) -> None:
        await self._status(_THINKING)
        try:
            async for event in handle:
                if event.type == EventType.TEXT_MESSAGE_CONTENT:
                    self._text += event.delta
                    await self._maybe_flush()
                elif event.type == EventType.TOOL_CALL_START:
                    await self._status(f"is using {event.tool_call_name}…")
                elif event.type == EventType.RUN_FINISHED:
                    outcome = getattr(event, "outcome", None)
                    if getattr(outcome, "type", None) == "interrupt":
                        self.interrupts = list(outcome.interrupts)
                elif event.type == EventType.CUSTOM:
                    self._custom(event)
                elif event.type == EventType.RUN_ERROR:
                    self.failed = True
                    self._text += ("\n\n" if self._text else "") + _error_text(event)
            await self._finish()
        except asyncio.CancelledError:
            # The channel is shutting down mid-reply: say so where the person is looking, best-effort.
            self.failed = True
            await self._finish(suffix="\n\n_(interrupted — the server is restarting)_")
            raise
        except Exception:
            logger.exception("Slack: rendering the reply failed (conversation=%s)", handle.conversation_id)
            self.failed = True
            await self._finish(suffix=("\n\n" if self._text else "") + INTERNAL)
        finally:
            handle.cancel()
            await self._status("")

    def _custom(self, event: CustomEvent) -> None:
        value = event.value if isinstance(event.value, dict) else {}
        if event.name == PROPOSED_EVENT:
            self.memory_proposals.extend(c for c in value.get("candidates") or [] if isinstance(c, dict))
        elif event.name == SAVED_EVENT and value.get("summary"):
            self.memories_saved.append(str(value["summary"]))

    # --- the stream ---------------------------------------------------------------------------------

    async def _maybe_flush(self) -> None:
        if not self._streaming or self._frozen or len(self._text) <= len(self._sent):
            return
        if len(self._text) > self._limit:
            # Too long for one message: stream up to a line boundary near the limit, then stop — the
            # whole answer goes into the thread as a file when the turn finishes.
            lead = cut_at_line(self._text, self._lead_budget)
            self._frozen = True
            if len(lead) > len(self._sent) and lead.startswith(self._sent):
                await self._push(lead[len(self._sent) :], final=False)
            return
        now = time.monotonic()
        if self._stream_ts is not None and now - self._last_flush < self._interval:
            return
        await self._push(self._text[len(self._sent) :], final=False)
        self._last_flush = now

    async def _push(self, chunk: str, *, final: bool) -> None:
        try:
            if self._stream_ts is None:
                self._stream_ts = await self._client.start_stream(
                    channel=self._msg.channel_id,
                    thread_ts=self._msg.thread_ts,
                    recipient_team_id=self._msg.team_id,
                    recipient_user_id=self._msg.user_id,
                    text=chunk,
                )
                self.answer_ts = self.answer_ts or self._stream_ts
            elif final:
                await self._client.stop_stream(channel=self._msg.channel_id, ts=self._stream_ts, text=chunk)
            else:
                await self._client.append_stream(channel=self._msg.channel_id, ts=self._stream_ts, text=chunk)
            self._sent += chunk
        except SlackApiUnsupported as exc:
            logger.info("Slack: streaming unavailable (%s) — replying with one message", exc)
            await self._abandon_stream()
        except Exception:
            logger.exception("Slack: the streamed reply broke off — finishing with one message")
            await self._abandon_stream()

    async def _abandon_stream(self) -> None:
        """Slack will not take the rest of this stream. Close what is open — otherwise the message
        sits in its streaming state above the plain fallback forever — then let ``_finish`` post the
        remainder as messages. Best-effort: the stream may be the very thing that just failed."""
        self._streaming = False
        if self._stream_ts is None:
            return
        try:
            await self._client.stop_stream(channel=self._msg.channel_id, ts=self._stream_ts, text="")
        except Exception as exc:
            logger.debug("Slack: could not close the broken stream in %s: %s", self._msg.channel_id, exc)

    async def _finish(self, *, suffix: str = "") -> None:
        self._text += suffix
        if self._streaming and self._stream_ts is not None:
            if self._frozen or len(self._text) > self._limit:
                await self._push(await self._overflow_tail(), final=True)
            else:
                await self._push(self._text[len(self._sent) :] + self._notice, final=True)
            if self._streaming:
                return
            if self._frozen:
                return  # the stream carried the lead and the file the whole; nothing is left to post
        # No stream (never started, or it broke): whatever is not yet delivered goes as messages.
        remaining = self._text[len(self._sent) :] if self._stream_ts is not None else self._text
        if not remaining.strip():
            if self._stream_ts is None and not self.interrupts:  # an interrupt is answered by its question
                await self._post_answer(NO_REPLY + self._notice)
            return
        await self._post_answer(remaining + self._notice)

    async def _overflow_tail(self) -> str:
        """How an over-long stream ends: its open fence closed, an ellipsis, and the note that the
        whole answer is attached — or that it was cut, when the upload is refused."""
        uploaded = await self._upload(self._text.strip(), filename := filename_now())
        tail = closed(self._sent + _ELLIPSIS)[len(self._sent) :]
        note = POINTER_NOTE.format(filename=filename) if uploaded else TRUNCATED_NOTE
        return f"{tail}\n\n{note}{self._notice}"

    # --- posted messages ----------------------------------------------------------------------------

    async def _post_answer(self, body: str) -> None:
        """One posted message for ``body``, as Block Kit: a long body becomes its lead with the
        whole uploaded as a file; blocks Slack would refuse (too many tables, too much text) are cut
        with a note — and the whole uploaded, so nothing is lost."""
        long = split(body, limit=self._limit)
        if long is not None:
            body = (
                f"{long.lead}\n\n{long.note}"
                if await self._upload(long.document, long.filename)
                else truncate(body, self._limit)
            )
        blocks, cut = MarkdownConverter.to_blocks_checked(body)
        if cut and long is None and await self._upload(body.strip(), filename := filename_now()):
            blocks[-1] = {"type": "section", "text": {"type": "mrkdwn", "text": POINTER_NOTE.format(filename=filename)}}
        fallback = MarkdownConverter.to_mrkdwn(body)
        if len(fallback) > _POST_CHUNK:
            fallback = fallback[: _POST_CHUNK - 1] + _ELLIPSIS
        try:
            ts = await self._client.post_message(
                channel=self._msg.channel_id, thread_ts=self._msg.thread_ts, text=fallback, blocks=blocks or None
            )
        except Exception:
            # Blocks Slack refused (`invalid_blocks`): the converted text, in message-sized pieces.
            logger.exception(
                "Slack: posting the reply as blocks failed in %s — posting it as text", self._msg.channel_id
            )
            text = MarkdownConverter.to_mrkdwn(body)
            for start in range(0, len(text), _POST_CHUNK):
                ts = await self._post(text[start : start + _POST_CHUNK])
                self.answer_ts = self.answer_ts or ts
            return
        self.answer_ts = self.answer_ts or ts

    async def _post(self, text: str) -> str | None:
        try:
            return await self._client.post_message(
                channel=self._msg.channel_id, thread_ts=self._msg.thread_ts, text=text
            )
        except Exception:
            logger.exception("Slack: could not post the reply in %s", self._msg.channel_id)
            return None

    async def _upload(self, document: str, filename: str) -> bool:
        try:
            await self._client.upload_file(
                channel=self._msg.channel_id,
                thread_ts=self._msg.thread_ts,
                content=document,
                filename=filename,
                title=DOCUMENT_TITLE,
            )
        except Exception:
            logger.warning(
                "Slack: could not upload the full answer to %s (files:write granted?) — truncating it",
                self._msg.channel_id,
                exc_info=True,
            )
            return False
        return True

    async def _status(self, status: str) -> None:
        # Assistant status is a DM affordance; elsewhere Slack refuses it and the reply is unaffected.
        try:
            await self._client.set_status(channel=self._msg.channel_id, thread_ts=self._msg.thread_ts, status=status)
        except Exception as exc:
            logger.debug("Slack: status not set in %s: %s", self._msg.channel_id, exc)


def _error_text(event: RunErrorEvent) -> str:
    """What the person reads for a turn that ended in ``RUN_ERROR``. Two codes are client
    vocabulary and get a sentence; every other message is the runtime's own wording — the same text
    the web UI shows for the same failure (the runtime redacts credentials before it reaches here)."""
    if event.code == "not_found":
        return NOT_FOUND
    if event.code == "conversation_busy":
        return BUSY
    return event.message or INTERNAL
