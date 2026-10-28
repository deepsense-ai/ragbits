"""What happens to one message a person addressed to the bot — off the request, on the channel's task.

The order is the order of cost and of consent. First, is this even ours (a reply inside a channel
thread the bot was never named in is not)? Then whose turn it is, which depends on *where* the message
was written (``places.py``, ADR 0197):

- in a **1:1 DM** it is the person's: the runtime resolves the Slack user through the identity seam
  and the channel vouches for nothing (ADR 0186); a person nobody linked is told how to link, a
  deactivated one is told so. Then the administrator's half: the account link's connection scope
  (``connections:slack``, ADR 0143), checked on every message so a revocation lands on the next one.
  The person's own connections and memory are theirs to use here, and only here;
- in a **channel or group DM** it is the place's: an administrator enabled it, and its turns run as
  the place's own account — its roles, grants, connections and memory — with the person who wrote
  recorded beside it as the turn's speaker. Nobody needs to have linked anything; a place nobody
  enabled is told so, and noted for the console.

Every refusal is said *in the thread*, because that is where they spoke. Then the thread: a Slack
thread is one conversation, owned by whoever its turns run as — the person in a DM, the place
elsewhere. A thread a *person* started in a channel before the channel was a place is never continued
as the place: the thread is pointed at a fresh conversation the place owns, the old one stays the
person's, private context and all, and the thread is told so (ADR 0199). The turn caps are charged
last, only for a message that is actually about to run — the speaker's and, in a place, the place's
too — and given back when the runtime does not admit the turn (busy, closing). Then the turn — a
``RunAgentInput`` to ``runtime.run_turn``, stamped ``slack`` (ADR 0171) — and the reply rendered as
Slack's stream (``chat.startStream`` …) or, where that is not on offer, as one Block Kit message; an
answer too long for Slack is a lead plus the whole as a file in the thread (ADR 0178).

A button the channel posted after the answer — Confirm / Cancel, Remember / No thanks — is claimed by
the person it was offered to, once, before it expires; and the click is held to the same checks a
message is, against the principal the turn ran as, so a place disabled or a link revoked since the
turn stopped resumes nothing.

Nothing here quotes a secret or an internal id; a failed turn's error text is the runtime's own, the
same the web UI shows.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from ag_ui.core import ResumeEntry, RunAgentInput, TextInputContent, UserMessage
from rb2.core.config import turns_per_hour
from rb2.core.events import new_id
from rb2.core.identity import Absent, Rejected, Resolved
from rb2.core.limits import FixedWindowLimit
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.runtime import AgentRuntime, ConversationBusy, RuntimeClosing

from .account_link import PROVIDER, slack_subject
from .attachments import read_files, skipped_note
from .blocks import escape_mrkdwn
from .client import AgentClient, SlackClient
from .config import SlackSettings, project_url
from .delivery import deliver_files
from .events import InboundMessage
from .interactions import (
    ANSWERED,
    ASKED,
    CHOICE,
    CHOICE_EXPIRED,
    CHOICE_PROMPT,
    CONFIRM,
    CONFIRM_PROMPT,
    CONFIRMATION_EXPIRED,
    CONFIRMED,
    DECLINE_PROMPT,
    DECLINED,
    DELETE_PROMPT,
    FOLLOW_UP_EXPIRED,
    FOLLOW_UP_PROMPT,
    FOLLOW_UPS,
    MEMORY,
    MEMORY_DISMISSED,
    MEMORY_EXPIRED,
    MEMORY_PROMPT,
    MEMORY_REFUSED,
    MEMORY_SAVED,
    MEMORY_WITHHELD,
    NOT_THE_ASKER,
    UNRECOGNISED,
    answer_text,
    choice_control,
    choice_token,
    choices_of,
    clicker,
    confirmation_control,
    confirmation_summary,
    decline_control,
    delete_control,
    delete_value,
    followup_control,
    is_approval,
    memory_control,
    memory_summary,
    picked,
    read_choice,
    respond,
)
from .memory import accept as accept_memories
from .places import UNAVAILABLE as PLACE_UNAVAILABLE
from .places import PlaceRefused, is_personal, place_principal, speaker_of
from .renderer import THINKING, Audience, NativeChunkStream, ReplyTarget, SlackRenderer
from .sessions import ActiveTurn, current_turn
from .store import EXTENSION_ID, Pending, ThreadStore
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
NOT_ENABLED = (
    "I'm not enabled in this conversation yet — ask an administrator to enable it in the project's console, "
    "or write to me in a direct message."
)
STARTING_OVER = (
    "This thread was started as one person's private conversation, before this channel had its own access. "
    "I'm continuing it as a new conversation of the channel — earlier messages in it are not carried over."
)
ATTACHMENTS_SKIPPED = "This agent doesn't read attachments — answering the text only."
ATTACHMENTS_ONLY = "This agent doesn't read attachments — write your question as text."
ATTACHMENTS_UNREADABLE = "I couldn't read any of the attached files — write your question as text."
BUSY = "Someone is replying in this thread right now — try again in a moment."
RESTARTING = "The server is restarting — send your message again in a moment."
INTERNAL = "Something went wrong while running the agent."

#: Streaming methods are Tier-2 rate limited (~20/min) — appends are coalesced to about one a second.
_APPEND_INTERVAL_S = 1.0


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
        # inside threads it already owns. A reply in someone else's thread is not addressed to us. A
        # group DM is a shared place like a channel (ADR 0197): it is asked by name too — every
        # message in it is not for the bot, and an unenabled one must not be answered at every line.
        known = await store.get_thread(msg.team_id, msg.channel_id, msg.thread_ts)
        if known is None and not is_personal(msg) and not msg.is_mention:
            return

        principal = await _principal_for(runtime, store, settings, msg, reply)
        if principal is None:
            return
        speaker = None if is_personal(msg) else speaker_of(msg.team_id, msg.user_id)
        if msg.has_files and not settings.uploads:
            # The application takes no uploads (`RagbitsApp.set_uploads`): say so rather than answer as
            # if the files were read.
            if not msg.text:
                await reply(ATTACHMENTS_ONLY)
                return
            await reply(ATTACHMENTS_SKIPPED)

        # The thread is the conversation; whoever its turns run as owns it — the person in a DM, the
        # place elsewhere. The row is written before the turn is admitted: a first message refused as
        # BUSY or INTERNAL leaves a thread row with no conversation behind it yet — the next message
        # reuses the row and the conversation catches up, so nothing is lost.
        thread, _created = await store.get_or_create_thread(
            msg.team_id,
            msg.channel_id,
            msg.thread_ts,
            tenant_id=principal.tenant_key,
            owner_user_id=principal.user_id,
        )
        if (thread.tenant_id, thread.owner_user_id) != (principal.tenant_key, principal.user_id):
            if not principal.is_place:
                # A DM thread whose owner is not who speaks now (the link was moved to another
                # account): never continued as somebody else.
                await reply(OTHER_TENANT if thread.tenant_id != principal.tenant_key else NOT_YOURS)
                return
            # A thread a person started here before the place had its own account (ADR 0199): their
            # conversation stays theirs — owner, memory, history — and the place starts its own.
            thread = await store.start_over(
                msg.team_id,
                msg.channel_id,
                msg.thread_ts,
                previous=thread,
                tenant_id=principal.tenant_key,
                owner_user_id=principal.user_id,
            )
            if (thread.tenant_id, thread.owner_user_id) != (principal.tenant_key, principal.user_id):
                await reply(NOT_YOURS)
                return
            logger.info("Slack: thread %s in %s continues as a fresh place conversation", msg.thread_ts, msg.channel_id)
            await reply(STARTING_OVER)

        # Charged last, for a message that is about to run: a refusal above costs nobody a turn, and
        # one the runtime refuses below (busy, closing, a failed start) is given back.
        if (active := current_turn()) is not None and active.stopped:
            return  # stopped before it started: nothing runs, nothing is charged
        cap_keys = _cap_keys(principal, msg.team_id, msg.user_id)
        if not self._charge(cap_keys):
            await reply(TOO_MANY)
            return

        parts: list = []
        notice = ""
        if msg.has_files and settings.uploads:
            # Downloaded with the token current now, judged against the caps the gate holds; what
            # cannot be taken is named under the answer rather than refusing the message.
            try:
                parts, skipped = await read_files(msg.files, client, runtime.upload_limits)
            except asyncio.CancelledError:
                if (active := current_turn()) is not None and active.stopped:
                    self._refund(cap_keys)  # stopped before the turn started: nothing was spent
                raise
            notice = skipped_note(skipped)
            if not parts and not msg.text:
                self._refund(cap_keys)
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
                viewing=msg.viewing.as_forwarded() if msg.viewing is not None else None,
            ),
        )
        await self._run(runtime, store, client, settings, msg, principal, run_input, speaker=speaker, notice=notice)

    def _charge(self, keys: tuple[str, ...]) -> bool:
        """Charge every window ``keys`` names, or none: a speaker over their own cap costs the place
        nothing, and a place over its cap costs the speaker nothing."""
        charged: list[str] = []
        for key in keys:
            if self._turn_cap.check(key):
                self._refund(tuple(charged))
                return False
            charged.append(key)
        return True

    def _refund(self, keys: tuple[str, ...]) -> None:
        for key in keys:
            self._turn_cap.refund(key)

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
        pending = await _claim(store, client, payload, str(action.get("value") or ""), CONFIRM, CONFIRMATION_EXPIRED)
        if pending is None:
            return
        await respond(client, response_url, CONFIRMED if approved else DECLINED)
        entries = [
            ResumeEntry(interrupt_id=interrupt_id, status="resolved", payload={"approved": approved})
            for interrupt_id in pending.data.get("interrupts", [])
        ]
        await self._resume(runtime, store, client, settings, pending, entries)

    async def answer(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        payload: dict,
        action: dict,
        *,
        decline: bool,
    ) -> None:
        """The asker answered an interrupt that is not a plain approval: a pick from its choices —
        read back by index against the ``response_schema`` kept with the token, and resumed with the
        payload that schema describes — or Decline, which resumes every interrupt it stood for as
        ``cancelled``. Claimed once, by its asker, before it expires, like any button of the channel's."""
        response_url = str(payload.get("response_url") or "")
        token = str(action.get("value") or "") if decline else (choice_token(action) or "")
        pending = await _claim(store, client, payload, token, CHOICE, CHOICE_EXPIRED)
        if pending is None:
            return
        interrupt_ids = [str(i) for i in pending.data.get("interrupts") or []]
        if decline:
            await respond(client, response_url, DECLINED)
            entries = [ResumeEntry(interrupt_id=interrupt_id, status="cancelled") for interrupt_id in interrupt_ids]
        else:
            value = read_choice(pending.data.get("schema"), action) if len(interrupt_ids) == 1 else None
            if value is None:
                # A value the channel never offered (an edited click): the token is spent, nothing resumes.
                await respond(client, response_url, UNRECOGNISED)
                return
            await respond(client, response_url, ANSWERED.format(answer=escape_mrkdwn(answer_text(value))))
            entries = [ResumeEntry(interrupt_id=interrupt_ids[0], status="resolved", payload=value)]
        await self._resume(runtime, store, client, settings, pending, entries)

    async def follow_up(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        payload: dict,
        action: dict,
    ) -> None:
        """The asker picked a suggested next question: claim the suggestions once, say the question
        in the thread — in a shared space everyone should see what was asked — and handle it as the
        asker's own message, held to every check a message is (who they are now, the place, the
        thread, the turn cap)."""
        response_url = str(payload.get("response_url") or "")
        pick = picked(action)
        if pick is None:
            await respond(client, response_url, UNRECOGNISED)
            return
        token, index = pick
        pending = await _claim(store, client, payload, token, FOLLOW_UPS, FOLLOW_UP_EXPIRED)
        if pending is None:
            return
        questions = [str(q) for q in pending.data.get("questions") or []]
        if index >= len(questions):
            await respond(client, response_url, UNRECOGNISED)
            return
        question = questions[index]
        asked = ASKED.format(user=pending.slack_user, text=escape_mrkdwn(question))
        await respond(client, response_url, asked)
        msg = _message_of(pending)
        ts: str | None = None
        if not is_personal(msg):
            try:
                ts = await client.post_message(channel=msg.channel_id, thread_ts=msg.thread_ts, text=asked)
            except Exception:
                logger.warning("Slack: could not say the follow-up question in %s", msg.channel_id, exc_info=True)
        await self(runtime, store, client, settings, replace(msg, text=question, ts=ts or msg.thread_ts))

    async def _resume(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        pending: Pending,
        entries: list[ResumeEntry],
    ) -> None:
        """Resume the turn a claimed button stood for with ``entries`` — held to the checks a message
        is: who the turn runs as is asked again (a person unlinked or revoked, or a place disabled,
        since the turn stopped resumes nothing), only the principal the turn stopped under resumes it
        (a thread that started over since is someone else's now), and the turn cap is charged."""
        msg = _message_of(pending)
        reply = _Replier(client, msg)
        principal = await _principal_for(runtime, store, settings, msg, reply)
        if principal is None:
            return
        if (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await reply(NOT_THE_ASKER)
            return
        if not self._charge(_cap_keys(principal, pending.team_id, pending.slack_user)):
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
            resume=entries,
        )
        speaker = None if is_personal(msg) else speaker_of(pending.team_id, pending.slack_user)
        await self._run(
            runtime, store, client, settings, msg, principal, run_input, speaker=speaker, user_text=pending.user_text
        )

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
        speaker: Speaker | None = None,
        notice: str = "",
        user_text: str | None = None,
    ) -> None:
        """Start the turn (the caps already charged; given back when the runtime refuses it), render
        it, and offer what follows the answer."""
        reply = _Replier(client, msg)
        cap_keys = _cap_keys(principal, msg.team_id, msg.user_id)
        active = current_turn()
        if active is not None and active.stopped:
            self._refund(cap_keys)  # stopped before the turn started: nothing runs, nothing is spent
            return
        try:
            handle = await runtime.run_turn(principal, run_input, channel=EXTENSION_ID, speaker=speaker)
        except asyncio.CancelledError:
            if active is not None and active.stopped:
                self._refund(cap_keys)  # stopped while the turn was being admitted: nothing ran
            raise
        except ConversationBusy:
            self._refund(cap_keys)
            await reply(BUSY)
            return
        except RuntimeClosing:
            # A shutdown refusing the turn, not a failure of it: nothing to log, a reason to resend.
            self._refund(cap_keys)
            await reply(RESTARTING)
            return
        except Exception:
            self._refund(cap_keys)
            logger.exception("Slack: the turn could not start (conversation=%s)", run_input.thread_id)
            await reply(INTERNAL)
            return
        renderer = SlackRenderer(
            client,
            ReplyTarget.of(msg),
            # What the reply may say follows whose turn it is: a person's own DM may name their
            # connections and the project; a place's reply names nobody's (ADR 0197).
            audience=Audience.SHARED if principal.is_place else Audience.PERSONAL,
            append_interval_s=self._append_interval_s,
            long_answer_chars=settings.long_answer_chars,
            notice=notice,
            project_url=project_url(),
            chunks=NativeChunkStream(client) if isinstance(client, AgentClient) else None,
            status=_session_status(active) if active is not None else None,
        )
        if active is not None:
            # The thread's active turn (``sessions.py``): a native Stop now cancels this turn's
            # handle — the runtime tears the SDK run down and records the delivered prefix — and
            # finishes the reply as stopped. Who stops it is held to the requester, never to whoever
            # the turn runs as; the principal is recorded beside them, not instead of them.
            active.principal = principal
            active.shared = principal.is_place
            # Only a Stop the registry accepted reaches the renderer — with the streams Slack already
            # ended for it — so a stream Slack closes on its own never ends the turn.
            active.on_stop(lambda: renderer.stop(finalized=active.finalized))
            if not active.bind(handle):
                await renderer.render(handle)  # cancelled already: drained, and ends as stopped
                return
        await renderer.render(handle)
        if renderer.stopped or (active is not None and active.stopped):
            return  # stopped: no confirmation to ask, nothing to offer after a reply cut short
        turn = _Turn(principal, run_input.thread_id, msg.text if user_text is None else user_text)
        await self._after_answer(runtime, store, client, settings, msg, turn, renderer)
        if active is not None:
            await active.session.settle("suspended" if renderer.interrupts else "active")

    async def _after_answer(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        renderer: SlackRenderer,
    ) -> None:
        """What follows the answer (ADR 0178). In the thread: the files the turn produced, read as the
        turn's own principal (``delivery.py``). For the asker alone: the question the turn stopped
        on — Confirm / Cancel, a pick-list, or Decline — otherwise a button to delete the answer in a
        shared space, what memory proposed, kept or withheld, and the questions it suggests next.
        Best-effort — a control that fails to post never touches the answer."""
        if renderer.files:
            await _deliver(runtime, client, msg, turn, renderer)
        if renderer.interrupts:
            await self._ask(store, client, settings, msg, turn, renderer.interrupts)
            return
        if not (is_personal(msg) or renderer.failed or renderer.answer_ts is None or not settings.offer_delete):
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
        if renderer.memories_withheld:
            # Why something was kept nowhere is written for the person who said it (ADR 0192): theirs
            # alone, never the thread's.
            reasons = [escape_mrkdwn(reason) for reason in renderer.memories_withheld]
            await _ephemeral(client, msg, MEMORY_WITHHELD, _section(memory_summary(MEMORY_WITHHELD, reasons)))
        if renderer.follow_ups and not renderer.failed:
            pending = _pending(FOLLOW_UPS, msg, turn, {"questions": renderer.follow_ups})
            token = await store.put_pending(pending, ttl=timedelta(seconds=settings.pending_ttl_s))
            await _ephemeral(client, msg, FOLLOW_UP_PROMPT, followup_control(token, renderer.follow_ups))

    async def _ask(
        self,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        interrupts: list,
    ) -> None:
        """The turn stopped for the asker's answer: say what is pending in the thread — where everyone
        sees it — and give the asker alone the control for it, whose value is a token for the
        interrupts kept in the channel's store (claimed once, expiring no later than they do).

        Plain approvals get Confirm / Cancel. One interrupt whose ``response_schema`` is a choice
        gets a pick-list (and Decline). Anything else — a schema Slack cannot collect, or several
        questions at once — gets Decline only, and, in a person's own DM, the web app to answer in;
        never an approval it was not asking for."""
        ttl = _ttl(settings, interrupts)
        await _Replier(client, msg)(confirmation_summary(interrupts))
        if all(is_approval(interrupt) for interrupt in interrupts):
            pending = _pending(CONFIRM, msg, turn, {"interrupts": [interrupt.id for interrupt in interrupts]})
            token = await store.put_pending(pending, ttl=ttl)
            await _ephemeral(client, msg, CONFIRM_PROMPT, confirmation_control(token))
            return
        single = interrupts[0] if len(interrupts) == 1 else None
        choice = single is not None and choices_of(single) is not None
        data = {
            "interrupts": [interrupt.id for interrupt in interrupts],
            "schema": single.response_schema if choice else None,
        }
        token = await store.put_pending(_pending(CHOICE, msg, turn, data), ttl=ttl)
        if choice:
            control = choice_control(token, single) or []
            await _ephemeral(client, msg, CHOICE_PROMPT, control)
        else:
            elsewhere = project_url() if not turn.principal.is_place else None
            await _ephemeral(client, msg, DECLINE_PROMPT, decline_control(token, project_url=elsewhere))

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
        # Stored as the principal the turn ran as — the place's own memory in a place, never the
        # clicker's — and only while that principal is still admitted.
        msg = _message_of(pending)
        principal = await _principal_for(runtime, store, settings, msg, _Replier(client, msg))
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
    viewing: list[dict] | None = None,
) -> dict:
    """A Slack turn's ``forwardedProps``: the pinned agent, and where in Slack the turn happened —
    for an agent whose tools act on that conversation (post to it, read its thread). ``ts`` is the
    message being answered, ``None`` on a confirmation resume; ``thread_ts`` equals it when the
    message started the thread. ``user_id`` is the speaker, never the principal. ``viewing`` is what
    the person had open in Slack when they wrote — data for the agent, never input to who the turn
    runs as."""
    slack = {
        "team_id": team_id,
        "channel_id": channel_id,
        "channel_type": channel_type,
        "user_id": user_id,
        "thread_ts": thread_ts,
        "ts": ts,
    }
    if viewing:
        slack["viewing"] = viewing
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


def _ttl(settings: SlackSettings, interrupts: list) -> timedelta:
    """How long a question's control stays good: the channel's setting, and never past the earliest
    ``expires_at`` an interrupt carries."""
    ttl = timedelta(seconds=settings.pending_ttl_s)
    now = datetime.now(timezone.utc)
    for interrupt in interrupts:
        raw = getattr(interrupt, "expires_at", None)
        try:
            expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
        except ValueError:
            continue
        if expires is not None:
            expires = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
            ttl = min(ttl, max(timedelta(0), expires - now))
    return ttl


async def _claim(
    store: ThreadStore, client: SlackClient, payload: dict, token: str, kind: str, expired: str
) -> Pending | None:
    """Claim the pending row a click's ``token`` names, once and by its own asker — or answer the
    click with why not (expired or already answered; someone else's) and ``None``."""
    response_url = str(payload.get("response_url") or "")
    pending = await store.claim_pending(token, kind=kind, slack_user=clicker(payload) or "")
    if pending is None:
        await respond(client, response_url, expired)
        return None
    if pending == STORE_NOT_YOURS:
        await respond(client, response_url, NOT_THE_ASKER, replace_original=False)
        return None
    assert isinstance(pending, Pending)
    return pending


async def _deliver(runtime: AgentRuntime, client: SlackClient, msg: InboundMessage, turn: _Turn, renderer) -> None:
    """The turn's files into the thread, read as the principal the turn ran as; what could not go is
    said in one line each — the reply already says the files stay with the conversation."""
    try:
        outcomes = await deliver_files(runtime, turn.principal, client, ReplyTarget.of(msg), renderer.files)
    except Exception:
        logger.exception("Slack: delivering the reply's files failed in %s", msg.channel_id)
        return
    notes = [outcome.note for outcome in outcomes if outcome.note]
    if notes:
        await _Replier(client, msg)("\n".join(notes))


def _section(text: str) -> list[dict]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


@dataclass(frozen=True)
class _Turn:
    """Who a turn ran as, in which conversation, on which words — what a button after it needs."""

    principal: Principal
    conversation_id: str
    user_text: str


def _cap_keys(principal: Principal, team_id: str, slack_user: str) -> tuple[str, ...]:
    """The turn-cap windows a turn is charged to: the principal's — the person's, or the place's —
    and in a place also the speaker's, so one person cannot spend a whole channel's hour."""
    own = f"{principal.tenant_key}:{principal.user_id}"
    return (own, f"slack-speaker:{team_id}:{slack_user}") if principal.is_place else (own,)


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


async def _principal_for(
    runtime: AgentRuntime, store: ThreadStore, settings: SlackSettings, msg: InboundMessage, reply: _Replier
) -> Principal | None:
    """Whose turn a message is (ADR 0197): the person's in a 1:1 DM, the place's anywhere else —
    ``None`` after saying in the thread why there is none."""
    if is_personal(msg):
        return await _who(runtime, settings, msg, reply)
    found = await place_principal(runtime, store, msg.team_id, msg.channel_id)
    if isinstance(found, PlaceRefused):
        if found == PLACE_UNAVAILABLE:
            await reply(UNAVAILABLE)
        else:
            await store.note_request(msg.team_id, msg.channel_id, msg.channel_type)
            await reply(NOT_ENABLED)
        return None
    return found


async def _who(
    runtime: AgentRuntime, settings: SlackSettings, msg: InboundMessage, reply: _Replier
) -> Principal | None:
    """Who is speaking in a 1:1 DM (ADR 0186) — the seam answers, the channel vouches for nothing —
    and whether the administrator lets them in from Slack (ADR 0143). ``None`` after telling them why
    not. A place's account is never a person's: a link resolving to one is refused."""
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
    if principal.is_place:
        await reply(NOT_LINKED.format(project_url=project_url()))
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


def _session_status(turn: ActiveTurn):
    """The renderer's status line, routed to the thread's agent session: the turn starting is the
    session ``processing`` (Slack's loading state and its Stop button), a step is its progress
    label, and the end is settled by :meth:`MessageHandler._run` once what follows the answer is
    known — ``active``, or ``suspended`` while a confirmation waits."""

    async def status(label: str) -> None:
        if label == THINKING:
            await turn.session.processing()
        elif label:
            await turn.session.progress(label)

    return status
