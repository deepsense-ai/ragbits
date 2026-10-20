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
that is not on offer, as one message.

Every refusal is a sentence a person can act on, in the thread. Nothing here quotes a secret or an
internal id; a failed turn's error text is the runtime's own, the same the web UI shows.
"""

from __future__ import annotations

import asyncio
import logging
import time

from ag_ui.core import EventType, RunAgentInput, RunErrorEvent, UserMessage
from rb2.core.config import turns_per_hour
from rb2.core.events import new_id
from rb2.core.identity import Absent, Rejected, Resolved
from rb2.core.limits import FixedWindowLimit
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime, ConversationBusy, RuntimeClosing, TurnHandle
from rb2.core.store import Permission

from .account_link import PROVIDER, slack_subject
from .client import SlackApiUnsupported, SlackClient
from .config import SlackSettings, project_url
from .events import InboundMessage
from .store import EXTENSION_ID, Thread, ThreadStore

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
ATTACHMENTS_SKIPPED = "I can't read attachments yet — answering the text only."
ATTACHMENTS_ONLY = "I can't read attachments yet — write your question as text."
BUSY = "Someone is replying in this thread right now — try again in a moment."
RESTARTING = "The server is restarting — send your message again in a moment."
INTERNAL = "Something went wrong while running the agent."
NO_REPLY = "The agent finished without a reply."
NOT_FOUND = "You don't have access to this conversation."

#: Slack's ``chat.postMessage`` ``text`` is capped at 4 000 characters; a long fallback is several.
_POST_CHUNK = 3_900
#: Streaming methods are Tier-2 rate limited (~20/min) — appends are coalesced to about one a second.
_APPEND_INTERVAL_S = 1.0
_THINKING = "is thinking…"


class MessageHandler:
    """The channel's default handler: one instance per channel, holding the per-user turn cap (the
    same ``RAGBITS_TURNS_PER_HOUR`` window the web channel enforces — a Slack message is a turn too)."""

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

        # Who is speaking (ADR 0174) — the seam answers, the channel vouches for nothing.
        outcome = await runtime.principal_for_identity(PROVIDER, slack_subject(msg.team_id, msg.user_id))
        match outcome:
            case Resolved(principal=principal):
                pass
            case Absent():
                await reply(NOT_LINKED.format(project_url=project_url()))
                return
            case Rejected(status_code=403):
                await reply(DEACTIVATED)
                return
            case Rejected(detail=detail):
                logger.warning("Slack: identity unavailable for %s: %s", msg.user_id, detail)
                await reply(UNAVAILABLE)
                return
            case _:
                return

        # The administrator's half (ADR 0143): the link's connection scope gates every message, not
        # just the link, and it fails closed — no scope source installed holds nothing. The no-auth
        # hatch's principal is not an account and holds nothing by construction, so there is nothing
        # for the gate to read there — local dev behaves as it does in the web UI.
        if settings.required_scope and not principal.anonymous:
            held = await runtime.held_scopes(principal)
            if held is None or settings.required_scope not in held:
                await reply(NOT_GRANTED)
                return
        if msg.has_files:
            # Files are not carried into the turn yet; say so rather than answer as if they were read.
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
        cap_key = f"{principal.tenant_key}:{principal.user_id}"
        if self._turn_cap.check(cap_key):
            await reply(TOO_MANY)
            return

        run_input = RunAgentInput(
            thread_id=thread.conversation_id,
            run_id=new_id(),
            state={},
            messages=[UserMessage(id=new_id(), role="user", content=msg.text)],
            tools=[],
            context=[],
            forwarded_props={"agent": settings.agent} if settings.agent else {},
        )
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
            logger.exception("Slack: the turn could not start (conversation=%s)", thread.conversation_id)
            await reply(INTERNAL)
            return
        await _Renderer(client, msg, principal, append_interval_s=self._append_interval_s).render(handle)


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
    last paragraph. Where the stream methods are refused (an older workspace, a channel type without
    them) everything is buffered and posted once. Whatever happens, the turn handle is cancelled on
    the way out — a reply nobody can deliver must not keep the agent running (ADR 0013).
    """

    def __init__(
        self, client: SlackClient, msg: InboundMessage, principal: Principal, *, append_interval_s: float
    ) -> None:
        self._client, self._msg, self._principal = client, msg, principal
        self._interval = append_interval_s
        self._stream_ts: str | None = None
        self._streaming = True  # until Slack says otherwise
        self._sent = ""  # what the stream already carries
        self._text = ""  # everything the turn produced
        self._last_flush = 0.0

    async def render(self, handle: TurnHandle) -> None:
        await self._status(_THINKING)
        try:
            async for event in handle:
                if event.type == EventType.TEXT_MESSAGE_CONTENT:
                    self._text += event.delta
                    await self._maybe_flush()
                elif event.type == EventType.TOOL_CALL_START:
                    await self._status(f"is using {event.tool_call_name}…")
                elif event.type == EventType.RUN_ERROR:
                    self._text += ("\n\n" if self._text else "") + _error_text(event)
            await self._finish()
        except asyncio.CancelledError:
            # The channel is shutting down mid-reply: say so where the person is looking, best-effort.
            await self._finish(suffix="\n\n_(interrupted — the server is restarting)_")
            raise
        except Exception:
            logger.exception("Slack: rendering the reply failed (conversation=%s)", handle.conversation_id)
            await self._finish(suffix=("\n\n" if self._text else "") + INTERNAL)
        finally:
            handle.cancel()
            await self._status("")

    # --- the stream ---------------------------------------------------------------------------------

    async def _maybe_flush(self) -> None:
        if not self._streaming or len(self._text) <= len(self._sent):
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
            await self._push(self._text[len(self._sent) :], final=True)
            if self._streaming:
                return
        # No stream (never started, or it broke): whatever is not yet delivered goes as messages.
        remaining = self._text[len(self._sent) :] if self._stream_ts is not None else self._text
        if not remaining.strip():
            if self._stream_ts is None:
                await self._post(NO_REPLY)
            return
        for start in range(0, len(remaining), _POST_CHUNK):
            await self._post(remaining[start : start + _POST_CHUNK])

    async def _post(self, text: str) -> None:
        try:
            await self._client.post_message(channel=self._msg.channel_id, thread_ts=self._msg.thread_ts, text=text)
        except Exception:
            logger.exception("Slack: could not post the reply in %s", self._msg.channel_id)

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
