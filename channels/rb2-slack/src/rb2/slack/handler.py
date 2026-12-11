"""What happens to one message a person addressed to the bot — off the request, on the channel's task.

The order is the order of cost and of consent. First, is this even ours (a reply inside a channel
thread the bot was never named in is not)? Then whose turn it is, which depends on *where* the message
was written (``locations.py``):

- in a **1:1 DM** it is the person's: the runtime resolves the Slack user through the identity seam
  and the channel vouches for nothing; a person nobody linked is told how to link, a
  deactivated one is told so. Then the administrator's half: the account link's connection scope
  (``connections:slack``), checked on every message so a revocation lands on the next one.
  The person's own connections and memory are theirs to use here, and only here;
- in a **channel or group DM** it is the location's: an administrator enabled it, and its turns run as
  its service account — its roles, grants, connections and memory — with the person who wrote
  recorded beside it as the turn's speaker. Nobody needs to have linked anything; a location nobody
  enabled is told so, and noted for the console.

Every refusal is said *in the thread*, because that is where they spoke. Then the thread: a Slack
thread is one conversation, owned by whoever its turns run as — the person in a DM, the location
elsewhere. A thread a *person* started in a channel before the channel was a location is never continued
as the location: the thread is pointed at a fresh conversation the location owns, the old one stays the
person's, private context and all, and the thread is told so. The turn caps are charged
last, only for a message that is actually about to run — the speaker's and, in a location, the location's
too — and given back when the runtime does not admit the turn (busy, closing). Then the turn — a
``RunAgentInput`` to ``runtime.run_turn``, stamped ``slack`` — and the reply rendered as
Slack's stream (``chat.startStream`` …) or, where that is not on offer, as one Block Kit message; an
answer too long for Slack is a lead plus the whole as a file in the thread.

A button the channel posted after the answer — Confirm / Cancel, Remember / No thanks — is claimed by
the person it was offered to, once, before it expires; and the click is held to the same checks a
message is, against the principal the turn ran as, so a location disabled or a link revoked since the
turn stopped resumes nothing.

Nothing here quotes a secret or an internal id; a failed turn's error text is the runtime's own, the
same the web UI shows.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from ag_ui.core import ResumeEntry, RunAgentInput, TextInputContent, UserMessage
from rb2.ext import Principal
from rb2.ext.channel import AgentRuntime, ConversationBusy, FixedWindowLimit, RuntimeClosing, new_id
from rb2.ext.config import turns_per_hour
from rb2.ext.identity import Absent, Rejected, Resolved, Speaker
from slack_sdk.errors import SlackApiError

from .account_link import PROVIDER, slack_subject
from .attachments import read_files, skipped_note
from .blocks import escape_mrkdwn
from .client import AgentClient, SlackClient
from .config import SlackSettings, connect_url, project_url
from .delivery import deliver_files
from .events import InboundMessage
from .forms import (
    FORM_ANSWERED,
    FORM_EXPIRED,
    FORM_PROMPT,
    answer_form_control,
    form_fields,
    form_view,
    read_submission,
)
from .home import HOME_LINK, memberships
from .i18n import CURRENT_LANGUAGE, in_language, tr, use_language_of
from .interactions import (
    ANSWERED,
    ASKED,
    CHOICE,
    CHOICE_EXPIRED,
    CHOICE_PROMPT,
    CONFIRM,
    CONFIRMATION_EXPIRED,
    CONFIRMED,
    DECLINE_PROMPT,
    DECLINED,
    FOLLOW_UP_EXPIRED,
    FOLLOW_UPS,
    MEMORY,
    MEMORY_DISMISSED,
    MEMORY_EXPIRED,
    MEMORY_PROMPT,
    MEMORY_REFUSED,
    MEMORY_SAVED,
    MEMORY_WITHHELD,
    NOT_THE_ASKER,
    NOT_THE_ASKER_NAMED,
    UNRECOGNISED,
    answer_text,
    card_of,
    card_title,
    choice_control,
    choice_token,
    choices_of,
    clicker,
    confirmation_blocks,
    confirmation_control,
    confirmation_summary,
    decline_control,
    delete_control,
    delete_value,
    dismiss,
    followup_control,
    is_approval,
    memory_control,
    memory_summary,
    payload_team,
    picked,
    read_choice,
    respond,
    slack_ids,
)
from .locations import NEVER_ENABLED, LocationRefused, auto_enable, is_personal, location_principal, speaker_of
from .locations import UNAVAILABLE as LOCATION_UNAVAILABLE
from .memory import accept as accept_memories
from .operator_requests import ask_blocks, ask_value
from .private import (
    AUTO_STARTED,
    CONNECT_FIRST,
    MAX_SHARE,
    NEEDS_DM,
    OFFER_DECLINED,
    OFFER_EXPIRED,
    PRIVATE_FAILED,
    PRIVATE_OFF,
    PRIVATE_SHARE,
    PRIVATE_START,
    SHARE_EXPIRED,
    SHARE_PROMPT,
    SHARE_REFUSED,
    SHARE_TOO_LONG,
    SHARE_UNCONFIRMED,
    STARTED,
    answer_blocks,
    offer_control,
    offer_prompt,
    share_control,
    shared_blocks,
)
from .renderer import LOCATION_CONTEXT, THINKING, THIS_CHANNEL, Audience, NativeChunkStream, ReplyTarget, SlackRenderer
from .sessions import ActiveTurn, current_turn
from .store import EXTENSION_ID, Pending, Thread, ThreadStore
from .store import NOT_YOURS as STORE_NOT_YOURS

logger = logging.getLogger("serve")

# --- what the bot says ------------------------------------------------------------------------------

# Recovery copy: what happened, what still works, and who can fix it — "a ragbits operator",
# never a Slack admin, and never a person's private connections. Written here, never by the model.
NOT_LINKED = "Connect your Slack account to {app} to chat with me here."
CONNECT_SLACK = "Connect Slack"
DEACTIVATED = "Your {app} access has been deactivated, so I can't help you here. An administrator can restore it."
NOT_GRANTED = (
    "Your Slack account is connected to {app}, but your {app} account doesn't have Slack access yet "
    "({scope}). Ask an administrator to add it."
)
UNAVAILABLE = "I can't check who you are right now — try again in a moment."
TOO_MANY = "Too many messages in the last hour — try again later."
OTHER_TENANT = "This thread belongs to a different organisation, so I can't continue it for you."
NOT_YOURS = "Only the person who started this thread can continue it here."
NOT_ENABLED = (
    "I'm not turned on in {location} yet, so I can't help here. An administrator has to enable it, and it's now "
    "listed as a request for them. Slack channel managers can't turn me on — it's a {app} permission."
)
DISABLED = (
    "I'm turned off in {location} right now, so I can't help here. An administrator can turn me back on; "
    "earlier threads here are kept."
)
REMOVED = "{location} no longer has its own {app} access, so I can't help here. An administrator can enable it again."
MISSING_SLACK_SCOPE = (
    "I can't tell what kind of conversation this is, so I can't turn myself on here: this Slack app is "
    "missing the {scope} permission. An administrator can add it to the app's manifest and reinstall the "
    "app, or enable this channel in the console."
)
STARTING_OVER = (
    "This thread was started as one person's private conversation, before this channel had its own access. "
    "I'm continuing it as a new conversation of the channel — earlier messages in it are not carried over."
)
FORM_NOT_RESUMED = "I couldn't go on with those answers just now — submit the form again in a moment."
FORM_UNAVAILABLE = "I couldn't open the form just now — click it again, or decline."
ATTACHMENTS_SKIPPED = "This agent doesn't read attachments — answering the text only."
ATTACHMENTS_ONLY = "This agent doesn't read attachments — write your question as text."
ATTACHMENTS_UNREADABLE = "I couldn't read any of the attached files — write your question as text."
BUSY = "Someone is replying in this thread right now — try again in a moment."
#: How a reply names a group DM (a channel Slack gave no name for is renderer.THIS_CHANNEL).
THIS_GROUP_DM = "this group DM"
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
        #: How the channel starts a remembered private turn — set by the channel that owns this
        #: handler; without it the asker is offered the choice instead.
        self.start_private: Callable[[AgentRuntime, SlackClient, str, InboundMessage], None] | None = None

    async def __call__(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        *,
        byline: str | None = None,
    ) -> None:
        use_language_of(msg.text)  # everything said in answer to it is in its language
        reply = _Replier(client, msg)

        # Is this ours? In a channel the bot hears everything; it answers what named it, and in a thread
        # it already owns, the replies of the person it is answering that name nobody else. A reply by
        # anyone else, or one naming someone else, is people talking among themselves. A group DM is a
        # shared location like a channel: it is asked by name too.
        known = await store.get_thread(msg.team_id, msg.channel_id, msg.thread_ts)
        if not is_personal(msg) and not msg.is_mention and not _continues(known, msg):
            return

        principal = await _principal_for(runtime, store, settings, msg, reply, client=client)
        if principal is None:
            return
        speaker = None if is_personal(msg) else speaker_of(msg.team_id, msg.user_id)
        if msg.has_files and not settings.uploads:
            # The application takes no uploads (`RagbitsApp.set_uploads`): say so rather than answer as
            # if the files were read.
            if not msg.text:
                await reply(tr(ATTACHMENTS_ONLY))
                return
            await reply(tr(ATTACHMENTS_SKIPPED))

        # The thread is the conversation; whoever its turns run as owns it — the person in a DM, the
        # location elsewhere. The row is written before the turn is admitted: a first message refused as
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
            if not principal.is_service_account:
                # A DM thread whose owner is not who speaks now (the link was moved to another
                # account): never continued as somebody else.
                await reply(tr(OTHER_TENANT) if thread.tenant_id != principal.tenant_key else tr(NOT_YOURS))
                return
            # A thread a person started here before the location ran as this account, moved here since: their
            # conversation stays theirs — owner, memory, history — and the location starts its own.
            thread = await store.start_over(
                msg.team_id,
                msg.channel_id,
                msg.thread_ts,
                previous=thread,
                tenant_id=principal.tenant_key,
                owner_user_id=principal.user_id,
            )
            if (thread.tenant_id, thread.owner_user_id) != (principal.tenant_key, principal.user_id):
                await reply(tr(NOT_YOURS))
                return
            logger.info(
                "Slack: thread %s in %s continues as a fresh location conversation", msg.thread_ts, msg.channel_id
            )
            await reply(tr(STARTING_OVER))

        if not is_personal(msg):
            await store.note_asker(thread, msg.user_id)

        # Charged last, for a message that is about to run: a refusal above costs nobody a turn, and
        # one the runtime refuses below (busy, closing, a failed start) is given back.
        if (active := current_turn()) is not None and active.stopped:
            return  # stopped before it started: nothing runs, nothing is charged
        cap_keys = _cap_keys(principal, msg.team_id, msg.user_id)
        if not self._charge(cap_keys):
            await reply(tr(TOO_MANY))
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
                await reply(tr(ATTACHMENTS_UNREADABLE) + notice)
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
        # A person's private thread from a location offers its answers back to that location.
        origin = thread.private_origin if is_personal(msg) and settings.private_follow_ups else None
        # The first reply of a location's thread says whose access it uses — the location's, by name.
        location = await _location_label(store, msg) if principal.is_service_account else None
        # Owed until an answer of this conversation actually reached the thread — not merely until the
        # thread row exists (a first message refused as busy, or one that failed, wrote that).
        context = (
            tr(LOCATION_CONTEXT).format(location=location)
            if principal.is_service_account and thread.answered_at is None
            else None
        )
        await self._run(
            runtime,
            store,
            client,
            settings,
            msg,
            principal,
            run_input,
            speaker=speaker,
            notice=notice,
            location=location,
            context=context,
            thread=thread,
            private_origin=origin,
            byline=byline,
        )

    def _charge(self, keys: tuple[str, ...]) -> bool:
        """Charge every window ``keys`` names, or none: a speaker over their own cap costs the location
        nothing, and a location over its cap costs the speaker nothing."""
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
        the decision — the same ``resume`` entries the web UI sends (``{"approved": …}``),
        so Cancel is a rejection the agent hears, not a silence."""
        response_url = str(payload.get("response_url") or "")
        pending = await _claim(
            store, client, payload, str(action.get("value") or ""), CONFIRM, tr(CONFIRMATION_EXPIRED)
        )
        if pending is None:
            return
        title = pending.data.get("title")
        if title:
            decided = tr("You confirmed: {title}") if approved else tr("You cancelled: {title}")
            ids = pending.data.get("slack_ids") or []
            await respond(client, response_url, decided.format(title=card_title(str(title), ids)))
        else:
            await respond(client, response_url, tr(CONFIRMED) if approved else tr(DECLINED))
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
        pending = await _claim(store, client, payload, token, CHOICE, tr(CHOICE_EXPIRED))
        if pending is None:
            return
        interrupt_ids = [str(i) for i in pending.data.get("interrupts") or []]
        if decline:
            await respond(client, response_url, tr(DECLINED))
            entries = [ResumeEntry(interrupt_id=interrupt_id, status="cancelled") for interrupt_id in interrupt_ids]
        else:
            value = read_choice(pending.data.get("schema"), action) if len(interrupt_ids) == 1 else None
            if value is None:
                # A value the channel never offered (an edited click): the token is spent, nothing resumes.
                await respond(client, response_url, tr(UNRECOGNISED))
                return
            await respond(client, response_url, tr(ANSWERED).format(answer=escape_mrkdwn(answer_text(value))))
            entries = [ResumeEntry(interrupt_id=interrupt_ids[0], status="resolved", payload=value)]
        await self._resume(runtime, store, client, settings, pending, entries)

    async def open_form(
        self, store: ThreadStore, client: SlackClient, settings: SlackSettings, payload: dict, action: dict
    ) -> None:
        """The asker clicked *Answer in a form*: open the modal on the click's ``trigger_id`` (it lives
        three seconds, so nothing slow runs first — one read of the row) and bind the row to the view
        Slack opened, so only a submission of that very view answers it. Someone else's click opens
        nothing."""
        response_url = str(payload.get("response_url") or "")
        token = str(action.get("value") or "")
        offered = await store.peek_pending(token)
        if offered is None or offered.kind != CHOICE or not offered.data.get("form"):
            await respond(client, response_url, tr(FORM_EXPIRED))
            return
        if offered.team_id != settings.team_id or offered.slack_user != clicker(payload):
            await respond(client, response_url, await _not_yours(store, token), replace_original=False)
            return
        fields = form_fields(list(offered.data.get("schemas") or []))
        trigger = payload.get("trigger_id")
        if fields is None or not isinstance(trigger, str) or not trigger:
            await respond(client, response_url, tr(FORM_EXPIRED))
            return
        view = form_view(token, list(offered.data.get("questions") or []), fields)
        try:
            opened = await client.web.views_open(trigger_id=trigger, view=view)
        except Exception:
            logger.warning("Slack: opening the answer form failed", exc_info=True)
            await respond(client, response_url, tr(FORM_UNAVAILABLE), replace_original=False)
            return
        view_id = ((opened.get("view") if hasattr(opened, "get") else None) or {}).get("id")
        if not view_id or not await store.note_pending(token, view_id=view_id, response_url=response_url):
            await respond(client, response_url, tr(FORM_EXPIRED))

    def form_submission(self, store: ThreadStore, settings: SlackSettings, payload: dict) -> FormSubmission:
        """The checks a ``view_submission`` of the answer form gets *before* it is acknowledged — the
        answer goes back in that acknowledgement: who submitted, from which workspace, which
        view, against which kept schemas. Returns the acknowledgement and, for a valid submission, the
        claimed row and the answers to resume with — the caller resumes after acknowledging."""
        return FormSubmission(self, store, settings, payload)

    async def answer_form(  # noqa: PLR0913 — one resume, field by field
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        pending: Pending,
        answers: list,
        *,
        token: str,
    ) -> None:
        """Resume the turn a held form stood for, each interrupt with its validated answer. Spent once
        the runtime admitted the turn; released for the asker to submit again when it never started
        (refused, busy, restarting) — the form is answered at most once, and never silently dropped
        short of a crash between the claim and the start."""
        response_url = str(pending.data.get("response_url") or "")
        interrupt_ids = [str(i) for i in pending.data.get("interrupts") or []]
        entries = [
            ResumeEntry(interrupt_id=interrupt_id, status="resolved", payload=answer)
            for interrupt_id, answer in zip(interrupt_ids, answers, strict=True)
        ]

        admitted = False

        async def started() -> None:
            nonlocal admitted
            admitted = True  # set before anything can fail: from here the row is never released
            try:
                await store.finish_pending(token)
            except Exception:
                # Still held, so never answered twice; it expires with its token.
                logger.warning("Slack: spending a form's row failed — left held until it expires", exc_info=True)
            # Best-effort and off the resume's path: a response_url that fails changes nothing.
            asyncio.ensure_future(respond(client, response_url, tr(FORM_ANSWERED)))

        try:
            started_turn = await self._resume(runtime, store, client, settings, pending, entries, on_start=started)
        except BaseException:
            if not admitted:
                await store.release_pending(token)
            raise
        if not started_turn and not admitted:
            await store.release_pending(token)
            asyncio.ensure_future(respond(client, response_url, tr(FORM_NOT_RESUMED), replace_original=False))

    # --- private personal work from a shared thread ----------------------------------------

    async def _private_offer(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        renderer: SlackRenderer,
        deletable: str = "",
    ) -> list[dict] | None:
        """After a location's answer that needed the asker's own access, what the asker alone
        is offered: to have it answered as them, held for review — started straight away when they chose
        *Always allow with review* — or, when their Slack account is not linked, how to link it. ``None``
        when the answer needed nothing of theirs. ``deletable`` is the answer's *Delete answer* value, kept
        on whatever replaces the offer."""
        if not renderer.personal_access_needed and not renderer.connections_needed:
            return None
        needs = renderer.personal_access_needed + [
            tr("{name} isn't set up here.").format(name=c.display_name) for c in renderer.connections_needed
        ]
        outcome = await runtime.principal_for_identity(PROVIDER, slack_subject(msg.team_id, msg.user_id))
        if not isinstance(outcome, Resolved) or outcome.principal.is_service_account:
            # Not linked: nothing can run as them; tell them how to make it possible, once, privately.
            guidance = offer_prompt(needs, template=tr(CONNECT_FIRST))
            return [_section(guidance)[0], _link_button(tr(CONNECT_SLACK), connect_url())]
        data = {
            "question": turn.user_text,
            "location": await _location_label(store, msg),
            # The service account the answer ran as: a start or a share later is refused if the
            # location resolves to another account, or none, by then.
            "location_account": [turn.principal.tenant_key, turn.principal.user_id],
            "deletable": deletable,
        }
        token = await store.put_pending(
            _pending(PRIVATE_START, msg, turn, data), ttl=timedelta(seconds=settings.pending_ttl_s)
        )
        person = outcome.principal
        if self.start_private is not None and await store.always_allows(person.tenant_key, person.user_id):
            self.start_private(runtime, client, token, msg)
            return _section(offer_prompt(needs, template=tr(AUTO_STARTED)))
        prompt = offer_prompt(needs)
        return offer_control(token, prompt)

    async def prepare_private(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        payload: dict,
        action: dict,
        *,
        remember: bool = False,
    ) -> tuple[Pending, InboundMessage, Principal] | None:
        """The asker accepted: claim the offer once, then open their private turn (:meth:`_open_private`);
        with ``remember`` (*Always allow with review*), their choice is recorded once they are checked."""
        response_url = str(payload.get("response_url") or "")
        pending = await _claim(store, client, payload, str(action.get("value") or ""), PRIVATE_START, tr(OFFER_EXPIRED))
        if pending is None:
            return None

        kept = delete_control(deletable) if (deletable := str(pending.data.get("deletable") or "")) else []

        async def say(text: str) -> None:
            await respond(client, response_url, text, blocks=_section(text) + kept)

        async def started() -> None:
            # "Working on it…" replaces the offer, and is removed once the answer is shown.
            await say(tr(STARTED))

        pending.data["started_url"] = response_url
        prepared = await self._open_private(runtime, store, client, settings, pending, say, started)
        if prepared is not None and remember:
            principal = prepared[2]
            await store.set_always_allow(principal.tenant_key, principal.user_id, allow=True)
        return prepared

    async def claim_remembered(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        token: str,
        msg: InboundMessage,
    ) -> tuple[Pending, InboundMessage, Principal] | None:
        """The asker chose *Always allow with review* earlier: their offer is claimed for them,
        by them, and opened exactly as a click would — every check included. What goes wrong is said to
        them alone in the location's thread."""
        pending = await store.claim_pending(token, kind=PRIVATE_START, slack_user=msg.user_id)
        if not isinstance(pending, Pending):
            return None
        use_language_of(pending.user_text)

        async def say(text: str) -> None:
            await _ephemeral(client, msg, text, _section(text))

        # Started unasked: the offer it answers already says so, so nothing announces the start.
        return await self._open_private(runtime, store, client, settings, pending, say, None)

    async def _open_private(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        pending: Pending,
        say: Callable[[str], Awaitable[None]],
        started: Callable[[], Awaitable[None]] | None,
    ) -> tuple[Pending, InboundMessage, Principal] | None:
        """Check the person as a DM is checked — linked, the link's scope, not deactivated, *now* — and
        start a fresh conversation they own, announced by ``started``. ``None`` after saying why not."""
        if not settings.private_follow_ups:
            # Switched off since the offer was made: an outstanding offer starts nothing.
            await say(tr(PRIVATE_OFF))
            return None
        if pending.team_id != settings.team_id:
            await say(tr(OFFER_EXPIRED))
            return None
        if not await _same_location(
            runtime, store, pending.team_id, pending.channel_id, pending.data.get("location_account")
        ):
            await say(tr(OFFER_EXPIRED))
            return None
        # The private conversation is keyed beside the location's thread, never on it — it is the
        # person's, not the location's — and nothing of it is posted there.
        question = str(pending.data.get("question") or pending.user_text)
        key = f"{pending.thread_ts}{PRIVATE_KEY}{new_id()}"
        private_msg = InboundMessage(
            team_id=pending.team_id,
            channel_id=pending.channel_id,
            channel_type=pending.channel_type,
            user_id=pending.slack_user,
            ts=key,
            thread_ts=key,
            text=question,
            is_mention=False,
        )
        principal = await _who(runtime, settings, private_msg, _Whisper(client, _message_of(pending)))
        if principal is None:
            await say(tr(OFFER_DECLINED))
            return None
        if started is not None:
            await started()
        return pending, private_msg, principal

    async def run_private(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        pending: Pending,
        dm_msg: InboundMessage,
        principal: Principal,
    ) -> None:  # `dm_msg`: the private conversation's own key, beside the location's thread
        """The private turn: a new conversation the person owns, its first message their own question
        — nothing of the location's — run as them, its answer shown to them alone in the location's
        thread. The person is resolved once more right before the turn is admitted, and access
        that changed in between (unlinked, ungranted, moved) runs nothing."""
        reply = _Whisper(client, _message_of(pending))
        now = await _who(runtime, settings, dm_msg, reply)
        if now is None:
            return
        if (now.tenant_key, now.user_id) != (principal.tenant_key, principal.user_id):
            await reply(tr(NOT_YOURS))
            return
        thread, _created = await store.get_or_create_thread(
            dm_msg.team_id,
            dm_msg.channel_id,
            dm_msg.thread_ts,
            tenant_id=now.tenant_key,
            owner_user_id=now.user_id,
        )
        origin = {
            "channel_id": pending.channel_id,
            "channel_type": pending.channel_type,
            "thread_ts": pending.thread_ts,
            "location": str(pending.data.get("location") or tr(THIS_CHANNEL)),
            "location_account": pending.data.get("location_account"),
        }
        await store.set_private_origin(thread, origin)
        if not self._charge(_cap_keys(now, dm_msg.team_id, dm_msg.user_id)):
            await reply(tr(TOO_MANY))
            return
        run_input = RunAgentInput(
            thread_id=thread.conversation_id,
            run_id=new_id(),
            state={},
            messages=[UserMessage(id=new_id(), role="user", content=dm_msg.text)],
            tools=[],
            context=[],
            # Where the question was asked, as data: the person's own Slack connection may read it.
            forwarded_props=_forwarded(
                settings,
                team_id=dm_msg.team_id,
                channel_id=pending.channel_id,
                channel_type=pending.channel_type,
                user_id=dm_msg.user_id,
                thread_ts=pending.thread_ts,
                ts=pending.thread_ts,
            ),
        )
        await self._run(
            runtime,
            store,
            client,
            settings,
            dm_msg,
            now,
            run_input,
            thread=thread,
            private_origin=origin,
            whisper_to=_message_of(pending),
            started_url=str(pending.data.get("started_url") or ""),
            deletable=str(pending.data.get("deletable") or ""),
        )

    async def decline_private(self, store: ThreadStore, client: SlackClient, payload: dict, action: dict) -> None:
        pending = await _claim(store, client, payload, str(action.get("value") or ""), PRIVATE_START, tr(OFFER_EXPIRED))
        if pending is not None:
            # Declined: the offer goes, nothing ran; the answer's Delete button stays.
            await dismiss(client, str(payload.get("response_url") or ""), keep=str(pending.data.get("deletable") or ""))

    async def _offer_share(
        self,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        renderer: SlackRenderer,
        origin: dict,
    ) -> None:
        """The exact answer a share would post, rendered as a reply is, to the person alone in the thread
        they asked in — and, for a turn in a DM thread taken private before, there too."""
        text = renderer.text
        if not text:
            return
        whisper = _Whisper(client, _origin_message(origin, msg.team_id, msg.user_id))
        answer = answer_blocks(text) if len(text) <= MAX_SHARE else None
        if answer is None:
            await (_Replier(client, msg) if is_personal(msg) else whisper)(tr(SHARE_TOO_LONG))
            return
        token = await store.put_pending(
            _pending(PRIVATE_SHARE, msg, turn, {"text": text, "origin": origin}),
            ttl=timedelta(seconds=settings.pending_ttl_s),
        )
        blocks = share_control(token, answer)
        if is_personal(msg):
            try:
                await client.post_message(
                    channel=msg.channel_id, thread_ts=msg.thread_ts, text=tr(SHARE_PROMPT), blocks=blocks
                )
            except Exception:
                logger.warning("Slack: offering to share a private answer failed", exc_info=True)
        # One token, claimed once, wherever it is clicked.
        await whisper(tr(SHARE_PROMPT), blocks=blocks)

    async def share_private(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        payload: dict,
        action: dict,
        *,
        keep: bool,
    ) -> None:
        """The person decided about their private answer: kept, or shared — exactly the text they
        were shown, after the person and the location are checked again."""
        response_url = str(payload.get("response_url") or "")
        pending = await _claim(store, client, payload, str(action.get("value") or ""), PRIVATE_SHARE, tr(SHARE_EXPIRED))
        if pending is None:
            return
        origin = dict(pending.data.get("origin") or {})
        location = str(origin.get("location") or tr(THIS_CHANNEL))
        if keep:
            # Kept: the answer stays theirs to read; only the Share / Keep buttons go.
            text = str(pending.data.get("text") or "")
            await respond(client, response_url, text[:MAX_SHARE], blocks=answer_blocks(text))
            return
        if not settings.private_follow_ups:
            # Switched off since the answer: an outstanding Share posts nothing.
            await respond(client, response_url, tr(PRIVATE_OFF))
            return
        whisper = _Whisper(client, _origin_message(origin, pending.team_id, pending.slack_user))
        principal = await _who(runtime, settings, _message_of(pending), whisper)
        if principal is None or (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await respond(client, response_url, tr(SHARE_REFUSED).format(reason=tr("your access changed.")))
            return
        channel_id = str(origin.get("channel_id") or "")
        if not await _same_location(runtime, store, pending.team_id, channel_id, origin.get("location_account")):
            await respond(
                client,
                response_url,
                tr(SHARE_REFUSED).format(reason=tr("{location} is not on any more.").format(location=location)),
            )
            return
        member_of = await memberships(client, pending.slack_user)
        if member_of is None or channel_id not in member_of:
            await respond(
                client,
                response_url,
                tr(SHARE_REFUSED).format(
                    reason=tr("I couldn't confirm you're in {location}.").format(location=location)
                ),
            )
            return
        text = str(pending.data.get("text") or "")
        rendered = answer_blocks(text)
        if rendered is None:
            await respond(client, response_url, tr(SHARE_TOO_LONG))
            return
        try:
            # Exactly the approved answer, rendered as the person saw it, broadcasts defused; its plain
            # fallback is shown as written — nothing parsed into a mention or a link, nothing unfurled. The
            # token is spent: whatever happens next, this click never posts twice.
            answer = await client.web.chat_postMessage(
                channel=channel_id,
                thread_ts=str(origin["thread_ts"]),
                text=escape_mrkdwn(text),
                blocks=shared_blocks(rendered, pending.slack_user),
                mrkdwn=False,
                parse="none",
                unfurl_links=False,
                unfurl_media=False,
                link_names=False,
            )
            ts = answer.get("ts") if hasattr(answer, "get") else None
        except SlackApiError as refused:
            # Slack answered, and the answer was no: nothing was posted.
            logger.info("Slack: a shared private answer was refused: %s", refused.response.get("error"))
            await respond(client, response_url, tr(SHARE_REFUSED).format(reason=tr("Slack refused the message.")))
            return
        except Exception:
            # No answer (a timeout, a dropped connection): Slack may have posted it. Never said to be
            # safe, never replayed — the person looks at the thread.
            logger.warning("Slack: posting a shared private answer could not be confirmed", exc_info=True)
            await respond(client, response_url, tr(SHARE_UNCONFIRMED).format(location=location))
            return
        if ts:
            try:
                await store.record_share(
                    pending.team_id,
                    channel_id,
                    str(origin["thread_ts"]),
                    ts,
                    tenant_id=principal.tenant_key,
                    account_id=principal.user_id,
                    conversation_id=pending.conversation_id,
                )
            except Exception:
                # Posted all the same: said as shared — never as something to try again.
                logger.exception("Slack: recording a share in %s failed", channel_id)
        await dismiss(client, response_url)  # the shared answer in the thread says it was shared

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
        asker's own message, held to every check a message is (who they are now, the location, the
        thread, the turn cap)."""
        response_url = str(payload.get("response_url") or "")
        pick = picked(action)
        if pick is None:
            await respond(client, response_url, tr(UNRECOGNISED))
            return
        token, index = pick
        pending = await _claim(store, client, payload, token, FOLLOW_UPS, tr(FOLLOW_UP_EXPIRED))
        if pending is None:
            return
        questions = [str(q) for q in pending.data.get("questions") or []]
        if index >= len(questions):
            await respond(client, response_url, tr(UNRECOGNISED))
            return
        question = questions[index]
        asked = tr(ASKED).format(user=pending.slack_user, text=escape_mrkdwn(question))
        await respond(client, response_url, asked)
        msg = _message_of(pending)
        # A picked question is addressed to the bot, whoever spoke in the thread since. In a shared
        # space everyone should see what was asked: said under the answer, in its one message.
        await self(
            runtime,
            store,
            client,
            settings,
            # The click's own time: later than everything already in the thread, which its readers read.
            replace(msg, text=question, ts=str(action.get("action_ts") or msg.thread_ts), is_mention=True),
            byline=None if is_personal(msg) else asked,
        )

    async def _resume(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        pending: Pending,
        entries: list[ResumeEntry],
        *,
        on_start: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """Resume the turn a claimed button stood for with ``entries`` — held to the checks a message
        is: who the turn runs as is asked again (a person unlinked or revoked, or a location disabled,
        since the turn stopped resumes nothing), only the principal the turn stopped under resumes it
        (a thread that started over since is someone else's now), and the turn cap is charged."""
        msg = _message_of(pending)
        if PRIVATE_KEY in pending.thread_ts:
            return await self._resume_private(runtime, store, client, settings, pending, entries, msg)
        reply = _Replier(client, msg)
        principal = await _principal_for(runtime, store, settings, msg, reply)
        if principal is None:
            return False
        if (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await reply(tr(NOT_THE_ASKER))
            return False
        if not self._charge(_cap_keys(principal, pending.team_id, pending.slack_user)):
            await reply(tr(TOO_MANY))
            return False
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
        origin = None
        if is_personal(msg) and settings.private_follow_ups:
            known = await store.get_thread(pending.team_id, pending.channel_id, pending.thread_ts)
            origin = known.private_origin if known is not None else None
        return await self._run(
            runtime,
            store,
            client,
            settings,
            msg,
            principal,
            run_input,
            speaker=speaker,
            user_text=pending.user_text,
            on_start=on_start,
            private_origin=origin,
        )

    async def _resume_private(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        pending: Pending,
        entries: list[ResumeEntry],
        msg: InboundMessage,
    ) -> bool:
        """Resume a private turn after its person's decision: checked as the person, run as them,
        unseen, and what it did said to them alone in the thread it came from."""
        thread = await store.get_thread(pending.team_id, pending.channel_id, pending.thread_ts)
        origin = thread.private_origin if thread is not None else None
        if origin is None:
            return False
        whisper = _Whisper(client, _origin_message(origin, pending.team_id, pending.slack_user))
        principal = await _who(runtime, settings, msg, whisper)
        if principal is None or (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await whisper(tr(NOT_THE_ASKER))
            return False
        if not settings.private_follow_ups:
            await whisper(tr(PRIVATE_OFF))
            return False
        if not self._charge(_cap_keys(principal, pending.team_id, pending.slack_user)):
            await whisper(tr(TOO_MANY))
            return False
        run_input = RunAgentInput(
            thread_id=pending.conversation_id,
            run_id=new_id(),
            state={},
            messages=[UserMessage(id=new_id(), role="user", content=pending.user_text)],
            tools=[],
            context=[],
            forwarded_props=_forwarded(
                settings,
                team_id=pending.team_id,
                channel_id=str(origin.get("channel_id") or ""),
                channel_type=origin.get("channel_type"),
                user_id=pending.slack_user,
                thread_ts=str(origin.get("thread_ts") or ""),
                ts=None,
            ),
            resume=entries,
        )
        return await self._run(
            runtime,
            store,
            client,
            settings,
            msg,
            principal,
            run_input,
            user_text=pending.user_text,
            thread=thread,
            private_origin=origin,
            whisper_to=_origin_message(origin, pending.team_id, pending.slack_user),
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
        location: str | None = None,
        context: str | None = None,
        thread: Thread | None = None,
        on_start: Callable[[], Awaitable[None]] | None = None,
        private_origin: dict | None = None,
        whisper_to: InboundMessage | None = None,
        started_url: str = "",
        deletable: str = "",
        byline: str | None = None,
    ) -> bool:
        """Start the turn (the caps already charged; given back when the runtime refuses it), render
        it, and offer what follows the answer. With ``whisper_to`` (a private turn) nothing is
        posted: the answer is rendered unseen and offered to the person alone in that thread."""
        reply = _Whisper(client, whisper_to) if whisper_to is not None else _Replier(client, msg)
        cap_keys = _cap_keys(principal, msg.team_id, msg.user_id)
        active = current_turn()
        if active is not None and active.stopped:
            self._refund(cap_keys)  # stopped before the turn started: nothing runs, nothing is spent
            return False
        try:
            handle = await runtime.run_turn(principal, run_input, channel=EXTENSION_ID, speaker=speaker)
        except asyncio.CancelledError:
            if active is not None and active.stopped:
                self._refund(cap_keys)  # stopped while the turn was being admitted: nothing ran
            raise
        except ConversationBusy:
            self._refund(cap_keys)
            await reply(tr(BUSY))
            return False
        except RuntimeClosing:
            # A shutdown refusing the turn, not a failure of it: nothing to log, a reason to resend.
            self._refund(cap_keys)
            await reply(tr(RESTARTING))
            return False
        except Exception:
            self._refund(cap_keys)
            logger.exception("Slack: the turn could not start (conversation=%s)", run_input.thread_id)
            await reply(tr(INTERNAL))
            return False
        if on_start is not None:
            # Admitted: what the caller does about it may fail or be cancelled, and must not leave an
            # admitted turn running unrendered — the handle is cancelled (its prefix recorded) first.
            try:
                await on_start()
            except BaseException:
                handle.cancel()
                raise
        renderer = SlackRenderer(
            UnseenClient(client) if whisper_to is not None else client,
            ReplyTarget.of(msg),
            # What the reply may say follows whose turn it is: a person's own DM may name their
            # connections and the project; a location's reply names nobody's.
            audience=Audience.SHARED if principal.is_service_account else Audience.PERSONAL,
            append_interval_s=self._append_interval_s,
            long_answer_chars=settings.long_answer_chars,
            notice=notice,
            project_url=project_url(),
            chunks=NativeChunkStream(client, settings.task_display_mode)
            if isinstance(client, AgentClient) and whisper_to is None
            else None,
            status=_session_status(active) if active is not None else None,
            location=location
            if location is not None
            else (await _location_label(store, msg) if principal.is_service_account else None),
            context=context,
            task_display_mode=settings.task_display_mode,
            personal_access=settings.private_follow_ups and principal.is_service_account,
            byline=byline,
        )
        if active is not None:
            # The thread's active turn (``sessions.py``): a native Stop now cancels this turn's
            # handle — the runtime tears the SDK run down and records the delivered prefix — and
            # finishes the reply as stopped. Who stops it is held to the requester, never to whoever
            # the turn runs as; the principal is recorded beside them, not instead of them.
            active.principal = principal
            active.shared = principal.is_service_account
            # Only a Stop the registry accepted reaches the renderer — with the streams Slack already
            # ended for it — so a stream Slack closes on its own never ends the turn.
            active.on_stop(lambda: renderer.stop(finalized=active.finalized))
            if not active.bind(handle):
                await renderer.render(handle)  # cancelled already: drained, and ends as stopped
                return True
        await renderer.render(handle)
        if thread is not None and renderer.answer_ts is not None and not renderer.failed:
            try:
                await store.mark_answered(thread)
            except Exception:
                logger.warning("Slack: recording the first answer in %s failed", msg.channel_id, exc_info=True)
        if renderer.stopped or (active is not None and active.stopped):
            return True  # stopped: no confirmation to ask, nothing to offer after a reply cut short
        turn = _Turn(principal, run_input.thread_id, msg.text if user_text is None else user_text)
        await self._after_answer(
            runtime,
            store,
            client,
            settings,
            msg,
            turn,
            renderer,
            private_origin=private_origin,
            started_url=started_url,
            deletable=deletable,
            resumed=bool(run_input.resume),
        )
        if active is not None:
            await active.session.settle("suspended" if renderer.interrupts else "active")
        return True

    async def _after_answer(
        self,
        runtime: AgentRuntime,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        renderer: SlackRenderer,
        *,
        private_origin: dict | None = None,
        started_url: str = "",
        deletable: str = "",
        resumed: bool = False,
    ) -> None:
        """What follows the answer. In the thread: the files the turn produced, read as the
        turn's own principal (``delivery.py``). For the asker alone: the question the turn stopped
        on — Confirm / Cancel, a pick-list, or Decline — otherwise a button to delete the answer in a
        shared space, what memory proposed, kept or withheld, and the questions it suggests next.
        Best-effort — a control that fails to post never touches the answer."""
        if private_origin is not None and not is_personal(msg):
            # A private turn: nothing of it was posted; the person alone sees what follows.
            origin = _origin_message(private_origin, msg.team_id, msg.user_id)
            whisper = _Whisper(client, origin)
            await dismiss(client, started_url, keep=deletable)  # "Working on it…" has done its job
            if renderer.interrupts and all(is_approval(i) for i in renderer.interrupts):
                # An action of theirs (a message sent as them): its card, to them alone, in the thread.
                await self._confirm_privately(store, client, settings, msg, turn, renderer.interrupts, whisper)
            elif renderer.interrupts:
                await whisper(tr(NEEDS_DM))
            elif renderer.failed or not renderer.text:
                await whisper(tr(PRIVATE_FAILED))
            elif resumed:
                # What a confirmed action did is theirs to read, not something to share.
                await whisper(renderer.text[:MAX_SHARE], blocks=answer_blocks(renderer.text))
            else:
                await self._offer_share(store, client, settings, msg, turn, renderer, private_origin)
            # What its memory proposed, kept or withheld is the person's too.
            await _memory_notes(store, client, settings, origin, turn, renderer)
            return
        if renderer.files:
            await _deliver(runtime, client, msg, turn, renderer)
        if renderer.interrupts:
            await self._ask(store, client, settings, msg, turn, renderer.interrupts)
            return
        await _memory_notes(store, client, settings, msg, turn, renderer)
        if private_origin is not None and not renderer.failed:
            await self._offer_share(store, client, settings, msg, turn, renderer, private_origin)
            return
        # Everything else the asker alone may do with this answer is one message: the
        # offer of their own access when the answer needed it, else the suggested next questions,
        # and — in a shared space — deleting the answer.
        deletable = ""
        if not (is_personal(msg) or renderer.failed or renderer.answer_ts is None or not settings.offer_delete):
            deletable = delete_value(settings.signing_secret, msg.channel_id, renderer.answer_ts, msg.user_id)
        controls: list[dict] = []
        if not renderer.failed and settings.private_follow_ups and turn.principal.is_service_account:
            controls = await self._private_offer(runtime, store, client, settings, msg, turn, renderer, deletable) or []
        if not controls and renderer.follow_ups and not renderer.failed:
            pending = _pending(FOLLOW_UPS, msg, turn, {"questions": renderer.follow_ups})
            token = await store.put_pending(pending, ttl=timedelta(seconds=settings.pending_ttl_s))
            controls = followup_control(token, renderer.follow_ups)
        if deletable:
            controls += delete_control(deletable)
        if controls:
            text = next((b["text"]["text"] for b in controls if b.get("type") == "section"), tr("Delete answer"))
            await _ephemeral(client, msg, text, controls)

    async def _confirm_privately(
        self,
        store: ThreadStore,
        client: SlackClient,
        settings: SlackSettings,
        msg: InboundMessage,
        turn: _Turn,
        interrupts: list,
        whisper: _Whisper,
    ) -> None:
        """A private turn stopped for the person's confirmation: its card and buttons, to them
        alone, in the thread they asked in — the decision resumes the private turn, unseen."""
        token = await store.put_pending(
            _pending(CONFIRM, msg, turn, _decision_data(interrupts)), ttl=_ttl(settings, interrupts)
        )
        blocks = confirmation_blocks(interrupts) + confirmation_control(token, interrupts)
        await whisper(confirmation_summary(interrupts), blocks=blocks)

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
        summary = confirmation_summary(interrupts)
        if all(is_approval(interrupt) for interrupt in interrupts):
            token = await store.put_pending(_pending(CONFIRM, msg, turn, _decision_data(interrupts)), ttl=ttl)
            control = confirmation_control(token, interrupts)
            if is_personal(msg):
                # Only the person reads their DM: the card and its buttons are one message, the
                # buttons last, and the decision replaces them in place.
                await _Replier(client, msg)(summary, blocks=confirmation_blocks(interrupts) + control)
                return
            # A shared thread sees what is asked; the asker alone gets the buttons.
            await _Replier(client, msg)(summary, blocks=confirmation_blocks(interrupts))
            await _ephemeral(client, msg, summary, control)
            return
        await _Replier(client, msg)(summary, blocks=confirmation_blocks(interrupts))
        single = interrupts[0] if len(interrupts) == 1 else None
        choice = single is not None and choices_of(single) is not None
        schemas = [getattr(interrupt, "response_schema", None) for interrupt in interrupts]
        # Several questions, or one Slack can collect only as a form: answered together in a modal
        # — the schemas stay here, behind the token.
        fields = None if choice else form_fields(schemas)
        data = {
            "interrupts": [interrupt.id for interrupt in interrupts],
            "schema": single.response_schema if choice else None,
        }
        if fields is not None:
            data.update(
                form=True,
                schemas=schemas,
                questions=[str(getattr(interrupt, "message", None) or "") for interrupt in interrupts],
            )
        token = await store.put_pending(_pending(CHOICE, msg, turn, data), ttl=ttl)
        if choice:
            control = choice_control(token, single) or []
            await _ephemeral(client, msg, tr(CHOICE_PROMPT), control)
        elif fields is not None:
            await _ephemeral(client, msg, tr(FORM_PROMPT), answer_form_control(token))
        else:
            elsewhere = project_url() if not turn.principal.is_service_account else None
            await _ephemeral(client, msg, tr(DECLINE_PROMPT), decline_control(token, project_url=elsewhere))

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
            await respond(client, response_url, tr(MEMORY_EXPIRED))
            return
        if pending == STORE_NOT_YOURS:
            await respond(
                client, response_url, await _not_yours(store, str(action.get("value") or "")), replace_original=False
            )
            return
        assert isinstance(pending, Pending)
        use_language_of(pending.user_text)
        if not accepted:
            await respond(client, response_url, tr(MEMORY_DISMISSED))
            return
        # Stored as the principal the turn ran as — the location's own memory in a location, never the
        # clicker's — and only while that principal is still admitted.
        msg = _message_of(pending)
        principal = await _principal_for(runtime, store, settings, msg, _Replier(client, msg))
        if principal is None or (principal.tenant_key, principal.user_id) != (pending.tenant_id, pending.user_id):
            await respond(client, response_url, tr(MEMORY_REFUSED))
            return
        try:
            saved = await accept_memories(runtime, pending)
        except Exception:
            logger.exception("Slack: storing accepted memories failed")
            saved = None
        if not saved:
            await respond(client, response_url, tr(MEMORY_REFUSED))
            return
        await respond(client, response_url, memory_summary(tr(MEMORY_SAVED), saved))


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
    runs as. ``language`` is the language the channel answers in, for what the application
    writes itself, such as a confirmation card."""
    slack = {
        "team_id": team_id,
        "channel_id": channel_id,
        "channel_type": channel_type,
        "user_id": user_id,
        "thread_ts": thread_ts,
        "ts": ts,
        "language": CURRENT_LANGUAGE.get(),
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
        await respond(client, response_url, await _not_yours(store, token), replace_original=False)
        return None
    assert isinstance(pending, Pending)
    use_language_of(pending.user_text)  # answered in the language of the message it continues
    return pending


async def _not_yours(store: ThreadStore, token: str) -> str:
    """Who a control belongs to, said to someone else who clicked it — the asker by mention, which
    Slack renders as their name for the clicker alone."""
    offered = await store.peek_pending(token)
    return tr(NOT_THE_ASKER_NAMED).format(user=offered.slack_user) if offered is not None else tr(NOT_THE_ASKER)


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
    """The turn-cap windows a turn is charged to: the principal's — the person's, or the location's —
    and in a location also the speaker's, so one person cannot spend a whole channel's hour."""
    own = f"{principal.tenant_key}:{principal.user_id}"
    return (own, f"slack-speaker:{team_id}:{slack_user}") if principal.is_service_account else (own,)


def _continues(thread: Thread | None, msg: InboundMessage) -> bool:
    """Whether an unnamed reply in a shared location continues the bot's thread: the person it last
    answered there, naming nobody else."""
    return thread is not None and thread.last_asker == msg.user_id and not msg.mentions_others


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
    runtime: AgentRuntime,
    store: ThreadStore,
    settings: SlackSettings,
    msg: InboundMessage,
    reply: _Replier,
    *,
    client: SlackClient | None = None,
) -> Principal | None:
    """Whose turn a message is: the person's in a 1:1 DM, the location's anywhere else —
    ``None`` after saying in the thread why there is none. A message — never a click — in a
    conversation with no location row may create it, where the automatic policy is on (``client``
    given)."""
    if is_personal(msg):
        return await _who(runtime, settings, msg, reply)
    found = await location_principal(runtime, store, msg.team_id, msg.channel_id)
    if found == NEVER_ENABLED and client is not None and settings.creates_locations:
        found = await auto_enable(runtime, store, settings, client, msg)
    if isinstance(found, LocationRefused):
        if found == LOCATION_UNAVAILABLE:
            await reply(tr(UNAVAILABLE))
        elif found.reason == "missing_slack_scope":
            await store.note_request(msg.team_id, msg.channel_id, msg.channel_type)
            await reply(tr(MISSING_SLACK_SCOPE).format(scope=found.detail or "channels:read"))
        elif found.reason == "disabled":
            await reply(tr(DISABLED).format(location=await _location_label(store, msg)))
        elif found.reason == "removed":
            await reply(tr(REMOVED).format(location=_capital(await _location_label(store, msg))))
        else:
            await store.note_request(msg.team_id, msg.channel_id, msg.channel_type)
            refusal = tr(NOT_ENABLED).format(location=await _location_label(store, msg))
            # A message, not a click: the refusal carries *Ask an operator*.
            await reply(
                refusal, blocks=ask_blocks(refusal, ask_value(settings.signing_secret, msg.team_id, msg.channel_id))
            )
        return None
    return found


async def _who(
    runtime: AgentRuntime, settings: SlackSettings, msg: InboundMessage, reply: _Replier
) -> Principal | None:
    """Who is speaking in a 1:1 DM — the seam answers, the channel vouches for nothing —
    and whether the administrator lets them in from Slack. ``None`` after telling them why
    not. A service account is never a person's: a link resolving to one is refused."""
    outcome = await runtime.principal_for_identity(PROVIDER, slack_subject(msg.team_id, msg.user_id))
    match outcome:
        case Resolved(principal=principal):
            pass
        case Absent():
            await reply(tr(NOT_LINKED), blocks=_not_linked_card())
            return None
        case Rejected(status_code=403):
            await reply(tr(DEACTIVATED))
            return None
        case Rejected(detail=detail):
            logger.warning("Slack: identity unavailable for %s: %s", msg.user_id, detail)
            await reply(tr(UNAVAILABLE))
            return None
        case _:
            return None
    if principal.is_service_account:
        await reply(tr(NOT_LINKED), blocks=_not_linked_card())
        return None
    # The administrator's half: the link's connection scope gates every message, not
    # just the link, and it fails closed — no scope source installed holds nothing. The no-auth
    # hatch's principal is not an account and holds nothing by construction, so there is nothing
    # for the gate to read there — local dev behaves as it does in the web UI.
    if settings.required_scope and not principal.anonymous:
        held = await runtime.held_scopes(principal)
        if held is None or settings.required_scope not in held:
            await reply(tr(NOT_GRANTED).format(scope=settings.required_scope))
            return None
    return principal


async def _location_label(store: ThreadStore, msg: InboundMessage) -> str:
    """How the thread names the location it is in: ``#name`` when its row knows it, otherwise by kind —
    never a guess at a name Slack did not give."""
    location = await store.get_location(msg.team_id, msg.channel_id)
    kind = (location.channel_type if location is not None else None) or msg.channel_type
    if location is not None and location.name and kind != "mpim" and _SLACK_NAME.fullmatch(location.name):
        return f"#{location.name}"
    return tr(THIS_GROUP_DM) if kind == "mpim" else tr(THIS_CHANNEL)


#: A Slack channel name as Slack allows one — lower-case letters, digits, ``-`` and ``_``. A stored name
#: that is anything else (an operator typed it) is never put into mrkdwn: the thread says "this channel".
_SLACK_NAME = re.compile(r"[a-z0-9][a-z0-9_\-]{0,79}")


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


async def _same_location(
    runtime: AgentRuntime, store: ThreadStore, team_id: str, channel_id: str, account: Any
) -> bool:
    """Whether ``channel_id`` still resolves to the very service account ``account`` named, enabled now."""
    found = await location_principal(runtime, store, team_id, channel_id)
    if isinstance(found, LocationRefused) or not isinstance(account, (list, tuple)) or len(account) != 2:
        return False
    return [found.tenant_key, found.user_id] == list(account)


async def _memory_notes(
    store: ThreadStore,
    client: SlackClient,
    settings: SlackSettings,
    msg: InboundMessage,
    turn: _Turn,
    renderer: SlackRenderer,
) -> None:
    """Memory decisions stand on their own: they are the asker's alone, after the answer.
    Why something was kept nowhere is written for the person who said it."""
    if renderer.memory_proposals:
        pending = _pending(MEMORY, msg, turn, {"candidates": renderer.memory_proposals})
        token = await store.put_pending(pending, ttl=timedelta(seconds=settings.pending_ttl_s))
        contents = [str(c.get("content") or "") for c in renderer.memory_proposals]
        await _ephemeral(client, msg, tr(MEMORY_PROMPT), memory_control(token, contents))
    elif renderer.memories_saved:
        summary = memory_summary(tr(MEMORY_SAVED), renderer.memories_saved)
        await _ephemeral(client, msg, tr(MEMORY_SAVED), _section(summary))
    if renderer.memories_withheld:
        reasons = [escape_mrkdwn(reason) for reason in renderer.memories_withheld]
        await _ephemeral(client, msg, tr(MEMORY_WITHHELD), _section(memory_summary(tr(MEMORY_WITHHELD), reasons)))


def _decision_data(interrupts: list) -> dict:
    """What a confirmation's control keeps: the interrupts it answers and, for one card, what the note
    after the decision names (its title, and the Slack ids the card said it names)."""
    cards = [card_of(interrupt) for interrupt in interrupts]
    card = cards[0] if len(cards) == 1 else None
    return {
        "interrupts": [interrupt.id for interrupt in interrupts],
        "title": card["title"] if card else None,
        "slack_ids": slack_ids(card),
    }


async def _ephemeral(client: SlackClient, msg: InboundMessage, text: str, blocks: list[dict]) -> None:
    try:
        await client.post_ephemeral(
            channel=msg.channel_id, user=msg.user_id, thread_ts=msg.thread_ts, text=text, blocks=in_language(blocks)
        )
    except Exception:
        logger.warning("Slack: could not post a control to %s in %s", msg.user_id, msg.channel_id, exc_info=True)


#: What separates a location thread's ts from the key of a private conversation taken from it.
PRIVATE_KEY = "~private~"


def _origin_message(origin: dict, team_id: str, user_id: str) -> InboundMessage:
    """The location's thread a private turn came from, as its asker's message there."""
    thread_ts = str(origin.get("thread_ts") or "")
    return InboundMessage(
        team_id=team_id,
        channel_id=str(origin.get("channel_id") or ""),
        channel_type=origin.get("channel_type"),
        user_id=user_id,
        ts=thread_ts,
        thread_ts=thread_ts,
        text="",
        is_mention=False,
    )


class UnseenClient:
    """A :class:`SlackClient` a private turn renders into: it reads as the real one and posts
    nothing — the answer reaches the person only as what follows it, to them alone."""

    def __init__(self, client: SlackClient) -> None:
        self._client = client

    @property
    def web(self) -> Any:
        return self._client.web

    async def bot_user_id(self) -> str:
        return await self._client.bot_user_id()

    async def download_file(self, url: str, *, max_bytes: int) -> Any:
        return await self._client.download_file(url, max_bytes=max_bytes)

    async def post_message(self, **_: Any) -> str:
        return PRIVATE_KEY

    async def start_stream(self, **_: Any) -> str:
        return PRIVATE_KEY

    async def append_stream(self, **_: Any) -> None:
        return None

    async def stop_stream(self, **_: Any) -> None:
        return None

    async def upload_file(self, **_: Any) -> None:
        return None

    async def post_ephemeral(self, **_: Any) -> None:
        return None

    async def delete_message(self, **_: Any) -> None:
        return None

    async def respond(self, *_: Any, **__: Any) -> None:
        return None

    async def set_status(self, **_: Any) -> None:
        return None

    async def set_session_status(self, **_: Any) -> None:
        return None

    async def rename_session(self, **_: Any) -> None:
        return None


class _Replier:
    """One in-thread reply — the same place for an answer and for a refusal (the user's decision)."""

    def __init__(self, client: SlackClient, msg: InboundMessage) -> None:
        self._client, self._msg = client, msg

    async def __call__(self, text: str, *, blocks: list[dict] | None = None) -> None:
        try:
            await self._client.post_message(
                channel=self._msg.channel_id, thread_ts=self._msg.thread_ts, text=text, blocks=in_language(blocks)
            )
        except Exception:
            logger.exception("Slack: could not post in %s", self._msg.channel_id)


def _link_button(label: str, url: str) -> dict:
    """A button that opens ``url`` — Slack still posts its click, which nothing acts on."""
    return {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": label},
                "url": url,
                "action_id": HOME_LINK,
                "style": "primary",
            }
        ],
    }


def _not_linked_card() -> list[dict]:
    """The DM refusal to someone not linked: what to do, and the button that does it."""
    return [_section(f"*{tr(NOT_LINKED)}*")[0], _link_button(tr(CONNECT_SLACK), connect_url())]


class _Whisper(_Replier):
    """A reply only the asker sees, in the thread they asked in."""

    async def __call__(self, text: str, *, blocks: list[dict] | None = None) -> None:
        await _ephemeral(self._client, self._msg, text, blocks or _section(text))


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


class FormSubmission:
    """One ``view_submission`` of the answer form, checked on the request: ``ack`` is what
    Slack is answered with — errors by ``block_id``, or a closing view — and ``pending``/``answers`` are
    set only for a submission that claimed its row."""

    def __init__(self, handler: MessageHandler, store: ThreadStore, settings: SlackSettings, payload: dict) -> None:
        self._store, self._settings, self._payload = store, settings, payload
        self.ack: dict = {}
        self.pending: Pending | None = None
        self.answers: list = []
        self.token = ""

    async def check(self) -> FormSubmission:
        payload, settings, store = self._payload, self._settings, self._store
        view = payload.get("view") if isinstance(payload.get("view"), dict) else {}
        token = str(view.get("private_metadata") or "")
        user = clicker(payload) or ""
        offered = await store.peek_pending(token) if token else None
        if offered is None or offered.kind != CHOICE or not offered.data.get("form"):
            self.ack = _closing(tr(FORM_EXPIRED))
            return self
        if payload_team(payload) != settings.team_id or offered.team_id != settings.team_id:
            # Another workspace's submission — the route refuses it before this, and so does this.
            self.ack = _closing(tr(FORM_EXPIRED))
            return self
        if offered.slack_user != user:
            self.ack = _closing(tr(NOT_THE_ASKER))
            return self
        if offered.data.get("view_id") != view.get("id"):
            # Not the view this row was opened as: a forged or a stale one answers nothing.
            self.ack = _closing(tr(FORM_EXPIRED))
            return self
        schemas = list(offered.data.get("schemas") or [])
        fields = form_fields(schemas)
        if fields is None:
            self.ack = _closing(tr(FORM_EXPIRED))
            return self
        read = read_submission(fields, len(schemas), view.get("state"))
        if read.errors:
            self.ack = {"response_action": "errors", "errors": read.errors}
            return self
        # The view binding is part of the claim: an Open that replaced the view since is seen here.
        claimed = await store.hold_pending(token, kind=CHOICE, slack_user=user, expect={"view_id": view.get("id")})
        if not isinstance(claimed, Pending):
            self.ack = _closing(tr(FORM_EXPIRED) if claimed is None else tr(NOT_THE_ASKER))
            return self
        self.ack = {"response_action": "clear"}
        self.pending, self.answers, self.token = claimed, read.answers, token
        return self


def _closing(text: str) -> dict:
    """An acknowledgement that turns the modal into one line saying why nothing was answered."""
    return {
        "response_action": "update",
        "view": {
            "type": "modal",
            "title": {"type": "plain_text", "text": tr("Answer")},
            "close": {"type": "plain_text", "text": tr("Close")},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
        },
    }
