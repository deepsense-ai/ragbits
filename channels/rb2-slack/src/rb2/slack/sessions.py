"""Agent sessions and the native Stop: what a Slack thread shows while the agent works, and how a
person's Stop reaches the work (``docs.slack.dev/ai/agent-sessions``).

Two objects, both per running turn, and one registry per channel:

- :class:`AgentSession` — the thread's session lifecycle in Slack. ``processing`` while the agent
  works (Slack's loading UX and its Stop button), ``active`` when it is ready for the next prompt,
  ``suspended`` when it waits on the person (a tool confirmation), ``closed`` when it will not answer
  again. The title and the initiator are given when the session is created. Slack times
  ``processing`` out after an hour, so a long turn re-sends it. Where the native methods are not
  offered (an app not declared as an agent, an older workspace, a test double without
  :class:`~rb2.slack.client.AgentClient`) the same calls fall back to the legacy
  ``assistant.threads.setStatus`` line — which Slack's compatibility bridge maps onto a session
  anyway — and the fallback is remembered for the channel for an hour. Every Slack call is
  best-effort and time-boxed: a status that cannot be set never touches the answer.
- :class:`ActiveTurn` — one piece of work running in a thread: the thread (workspace-qualified),
  the Slack person who triggered it (kept apart from the principal it executes as — the two differ
  whenever a thread runs as a channel's own identity), the turn handle once there is one, and the
  stop, once asked for.
- :class:`ActiveTurns` — the channel's registry of active turns by thread. A Stop is matched to the
  thread's turns, held to the :data:`StopPolicy` (by default only the person who triggered the work
  may stop it), and **cancels the work**: the bound :class:`~rb2.core.runtime.TurnHandle` when
  the handler has bound one — the runtime tears the SDK run down and records the delivered prefix
  as a cancelled turn — or otherwise the handler's own task, the same cancellation a shutdown drain
  uses. It never changes who a turn runs as, and it never stops a turn in another workspace's
  thread that happens to share a channel id and ``ts``.

The registry is in-process. That is the whole of it on the embedded store, where one process owns
the database and therefore every turn; a deployment that runs several channel processes against one
PostgreSQL schema delivers a Stop to whichever process Slack reached, and a Stop for a turn running
elsewhere answers :attr:`StopOutcome.NOTHING_RUNNING` here (a cross-process stop signal is not built).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Protocol

from .client import AgentClient, SessionStatus, SlackApiUnsupported, SlackClient
from .events import SlackUser, ThreadKey

logger = logging.getLogger("serve")

#: The legacy status line while the agent works — what ``assistant.threads.setStatus`` shows.
THINKING = "is thinking…"
#: What a stopped reply ends with, for a renderer finalising the message the person stopped.
STOPPED_NOTE = "_Stopped._"
#: Told — to the clicker alone — when someone other than who triggered the work presses Stop.
STOP_NOT_YOURS = "Only <@{user}> can stop this reply."

#: Slack moves a session out of ``processing`` after an hour; a turn still working re-sends it
#: comfortably before that.
PROCESSING_REFRESH_S = 45 * 60.0
#: How long one session call may take before it is abandoned — a hung status call must not hold up
#: a reply, a stop or a shutdown.
CALL_TIMEOUT_S = 5.0
#: After Slack says the native session methods are not offered, how long the channel uses the
#: legacy status line before asking again (the app may be declared an agent meanwhile).
NATIVE_RETRY_S = 3600.0
#: A session title derived from the message that started the thread is cut here (Slack takes 200).
TITLE_CHARS = 80


class Cancellable(Protocol):
    """What a stop cancels: a :class:`~rb2.core.runtime.TurnHandle` (or a test's stand-in)."""

    def cancel(self) -> None: ...


class StopOutcome(Enum):
    """What a Stop did."""

    #: The thread's work was cancelled.
    STOPPED = "stopped"
    #: Work is running, but the person who pressed Stop may not stop it (:data:`StopPolicy`).
    NOT_ALLOWED = "not_allowed"
    #: Nothing is running in the thread here — finished already, or after a restart.
    NOTHING_RUNNING = "nothing_running"


@dataclass(frozen=True)
class StopRequest:
    """A stop that landed: who asked (``None`` for the channel's own shutdown), and the streams Slack
    already finalised in response to the click."""

    by: SlackUser | None
    streaming_ts: tuple[str, ...] = ()
    reason: Literal["user", "shutdown"] = "user"


# --- the session lifecycle --------------------------------------------------------------------------


@dataclass
class SessionSupport:
    """Whether this channel's Slack app takes the native session methods — remembered across turns
    so an app that is not an agent costs one refused call an hour, not one per status change."""

    retry_after_s: float = NATIVE_RETRY_S
    clock: Callable[[], float] = time.monotonic
    _legacy_until: float = field(default=0.0, init=False)
    #: Why the native methods were last refused — for the console.
    reason: str | None = field(default=None, init=False)

    def native(self, client: SlackClient) -> bool:
        return isinstance(client, AgentClient) and self.clock() >= self._legacy_until

    def refused(self, reason: str) -> None:
        if self.clock() >= self._legacy_until:
            logger.info(
                "Slack: agent sessions not offered (%s) — using the assistant status line for %.0fs",
                reason,
                self.retry_after_s,
            )
        self._legacy_until = self.clock() + self.retry_after_s
        self.reason = reason

    @property
    def state(self) -> str:
        """``native`` or ``legacy (reason)`` — what the channel describes itself as using."""
        return "native" if self.clock() >= self._legacy_until else f"legacy ({self.reason})"


class AgentSession:
    """One thread's agent session, driven by the turn running in it.

    ``processing()`` when work starts (creating the session with ``title`` and ``initiator`` on the
    first call), ``progress(label)`` as it goes — a legacy status line; native sessions take no custom
    text, so there it only keeps the session alive — and ``settle(status)`` when it ends. ``aclose()``
    is the safety net: a session still ``processing`` when its turn leaves is settled ``active``, so
    no exit path leaves the loading UX up for the hour Slack would otherwise wait.

    Once its turn is stopped the session does not return to ``processing`` and settles ``active``
    whatever it is asked — a stopped turn waits on nobody."""

    def __init__(
        self,
        client: SlackClient,
        thread: ThreadKey,
        *,
        support: SessionSupport,
        initiator: str | None = None,
        title: str | None = None,
        refresh_s: float = PROCESSING_REFRESH_S,
        call_timeout_s: float = CALL_TIMEOUT_S,
        stopped: Callable[[], bool] = lambda: False,
    ) -> None:
        self._client, self.thread, self._support = client, thread, support
        self._initiator, self._title = initiator, title
        self._refresh_s, self._timeout = refresh_s, call_timeout_s
        self._stopped = stopped
        self._lock = asyncio.Lock()
        self._heartbeat: asyncio.Task | None = None
        self._label = THINKING
        #: The status last set by this session (``None`` before the first).
        self.status: SessionStatus | None = None

    async def processing(self) -> None:
        if self._stopped():
            return
        async with self._lock:
            await self._send("processing", label=THINKING, creating=self.status is None)
            self.status = "processing"
        self._start_heartbeat()

    async def progress(self, label: str) -> None:
        """A step the agent is on ("is using search…"). Shown on the legacy status line only."""
        if self._stopped() or self.status != "processing":
            return
        self._label = label
        if not self._support.native(self._client):
            async with self._lock:
                await self._send("processing", label=label)

    async def settle(self, status: Literal["active", "suspended", "closed"] = "active") -> None:
        if self._stopped() and status == "suspended":
            status = "active"
        await self._stop_heartbeat()
        async with self._lock:
            if self.status == status:
                return
            await self._send(status, label="", creating=self.status is None)
            self.status = status

    async def rename(self, title: str) -> None:
        """Retitle the session (an agent naming the conversation). Native only — best-effort."""
        title = title.strip()
        if not title or not self._support.native(self._client):
            return
        assert isinstance(self._client, AgentClient)
        await self._call(
            self._client.rename_session(channel=self.thread.channel_id, thread_ts=self.thread.thread_ts, title=title),
            "rename",
        )

    async def aclose(self) -> None:
        await self._stop_heartbeat()
        if self.status == "processing":
            await self.settle("active")

    # --- the machinery ------------------------------------------------------------------------------

    async def _send(self, status: SessionStatus, *, label: str, creating: bool = False) -> None:
        client, thread = self._client, self.thread
        if self._support.native(client):
            assert isinstance(client, AgentClient)
            call = client.set_session_status(
                channel=thread.channel_id,
                thread_ts=thread.thread_ts,
                status=status,
                title=self._title if creating else None,
                initiator_user_id=self._initiator if creating else None,
            )
            try:
                await self._call(call, status, quiet=False)
                return
            except SlackApiUnsupported as exc:
                self._support.refused(str(exc))
        # The legacy line: a non-empty status is "processing" through Slack's bridge, an empty one
        # "active" — it has no "suspended" or "closed", and is a DM affordance elsewhere refused.
        legacy = label if status == "processing" else ""
        with contextlib.suppress(SlackApiUnsupported):
            await self._call(
                client.set_status(channel=thread.channel_id, thread_ts=thread.thread_ts, status=legacy), status
            )

    async def _call(self, call: Awaitable[object], what: str, *, quiet: bool = True) -> None:
        """One Slack call, time-boxed and never raising — except ``SlackApiUnsupported`` when
        ``quiet`` is off, which is how ``_send`` learns to fall back."""
        try:
            await asyncio.wait_for(call, self._timeout)
        except asyncio.CancelledError:
            raise
        except SlackApiUnsupported:
            if not quiet:
                raise
        except Exception as exc:
            logger.debug("Slack: session %s not set in %s: %s", what, self.thread.channel_id, exc)

    def _start_heartbeat(self) -> None:
        if self._heartbeat is None or self._heartbeat.done():
            self._heartbeat = asyncio.ensure_future(self._beat())

    async def _beat(self) -> None:
        # A beat runs only while it is the session's heartbeat. The cancel alone cannot end it: on
        # Python 3.10 ``asyncio.wait_for`` loses a cancel that lands just as its Slack call returns,
        # and ``settle`` would then wait on a heartbeat that never stops.
        me = asyncio.current_task()
        while self._heartbeat is me:
            await asyncio.sleep(self._refresh_s)
            if self._heartbeat is not me or self._stopped() or self.status != "processing":
                return
            async with self._lock:
                await self._send("processing", label=self._label)

    async def _stop_heartbeat(self) -> None:
        # Detached before the cancel: a beat that outlives the cancel sees it is no longer the heartbeat.
        task, self._heartbeat = self._heartbeat, None
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# --- the work running in a thread -------------------------------------------------------------------


class ActiveTurn:
    """One piece of work running in a Slack thread — what a Stop is matched to and cancels.

    ``requester`` is the Slack person whose message (or click) started it; ``principal`` is who it
    executes as, set by the handler once it knows — a person, or a channel's own identity. They are
    kept apart on purpose: attribution is never the execution identity, and a Stop is authorised
    against the requester, never against whoever the turn runs as. ``shared`` says the thread is a
    shared space (a channel or a group DM) rather than a one-to-one DM — what a broader
    :data:`StopPolicy` may read."""

    #: The thread's session lifecycle, driven by this turn.
    session: AgentSession

    def __init__(self, thread: ThreadKey, requester: SlackUser) -> None:
        self.thread, self.requester = thread, requester
        self.principal: object | None = None
        self.shared = False
        self.stop: StopRequest | None = None
        self._handle: Cancellable | None = None
        self._on_stop: list[Callable[[], object]] = []
        #: What a stop cancels while no handle is bound — the handler's task, set by the channel.
        self.cancel_work: Callable[[], object] | None = None

    @property
    def stopped(self) -> bool:
        return self.stop is not None

    @property
    def bound(self) -> bool:
        """Whether the runtime admitted a turn for this work (:meth:`bind`) — a stop before that
        cancelled nothing the turn cap should be charged for."""
        return self._handle is not None

    @property
    def finalized(self) -> tuple[str, ...]:
        """The streams Slack already ended in answer to the accepted Stop — empty before one."""
        return self.stop.streaming_ts if self.stop is not None else ()

    def bind(self, handle: Cancellable) -> bool:
        """The turn this work started: from now on a stop cancels it — the runtime's own
        cancellation, which records the delivered prefix and releases the conversation — instead
        of the whole handler. ``False`` (and the handle cancelled) when the stop came first."""
        self._handle = handle
        if self.stop is not None:
            handle.cancel()
            return False
        return True

    def on_stop(self, callback: Callable[[], object]) -> None:
        """Call ``callback`` when the turn is stopped — at once if it already is. For a renderer that
        finishes a stopped reply its own way (``SlackRenderer.stop``); a callback that raises is
        logged and does not keep the turn from stopping."""
        if self.stop is not None:
            _call_quietly(callback)
        else:
            self._on_stop.append(callback)

    def stream_stopped(self, ts: str | None) -> bool:
        """Whether Slack already finalised the stream ``ts`` in response to the Stop — appending to
        it, or stopping it again, can only fail."""
        return ts is not None and self.stop is not None and ts in self.stop.streaming_ts

    def _request_stop(self, request: StopRequest) -> None:
        if self.stop is not None:
            return
        self.stop = request
        callbacks, self._on_stop = self._on_stop, []
        for callback in callbacks:
            _call_quietly(callback)
        if self._handle is not None:
            self._handle.cancel()
        elif self.cancel_work is not None:
            self.cancel_work()


def _call_quietly(callback: Callable[[], object]) -> None:
    try:
        callback()
    except Exception:
        logger.exception("Slack: a stop callback failed")


#: Who may stop a turn: given the turn and the Slack person who pressed Stop, yes or no.
StopPolicy = Callable[[ActiveTurn, SlackUser], bool]


def requester_only(turn: ActiveTurn, by: SlackUser) -> bool:
    """Only the person who triggered the work stops it — the default, in every kind of space."""
    return by == turn.requester


def participants_in_shared_spaces(turn: ActiveTurn, by: SlackUser) -> bool:
    """The requester, and in a shared space anyone of the same workspace — for a channel whose
    every member may start the agent anyway, so stopping it grants nobody more than they have."""
    return by == turn.requester or (turn.shared and by.team_id == turn.thread.team_id)


_current: ContextVar[ActiveTurn | None] = ContextVar("ragbits_slack_active_turn", default=None)


def current_turn() -> ActiveTurn | None:
    """The active turn the calling handler runs under — set by the channel around every message
    and confirmation it hands a handler, ``None`` outside one."""
    return _current.get()


class ActiveTurns:
    """The channel's active turns, by thread — where a Stop finds the work to cancel."""

    def __init__(
        self,
        *,
        policy: StopPolicy = requester_only,
        support: SessionSupport | None = None,
        refresh_s: float = PROCESSING_REFRESH_S,
        call_timeout_s: float = CALL_TIMEOUT_S,
    ) -> None:
        self.policy = policy
        self.support = support or SessionSupport()
        self._refresh_s, self._timeout = refresh_s, call_timeout_s
        self._turns: dict[ThreadKey, list[ActiveTurn]] = {}

    def session(
        self, client: SlackClient, thread: ThreadKey, *, initiator: str | None = None, title: str | None = None
    ) -> AgentSession:
        """A session for ``thread`` that no turn drives — to settle one after a restart."""
        return AgentSession(
            client,
            thread,
            support=self.support,
            initiator=initiator,
            title=title,
            refresh_s=self._refresh_s,
            call_timeout_s=self._timeout,
        )

    @contextlib.asynccontextmanager
    async def track(
        self, thread: ThreadKey, requester: SlackUser, client: SlackClient, *, title: str | None = None
    ) -> AsyncIterator[ActiveTurn]:
        """Register work running in ``thread`` for as long as the block runs, as the
        :func:`current_turn` — so a task created inside the block sees it — and close its session
        on the way out, whatever the exit."""
        turn = ActiveTurn(thread, requester)
        turn.session = AgentSession(
            client,
            thread,
            support=self.support,
            initiator=requester.user_id,
            title=title,
            refresh_s=self._refresh_s,
            call_timeout_s=self._timeout,
            stopped=lambda: turn.stopped,
        )
        self._turns.setdefault(thread, []).append(turn)
        token = _current.set(turn)
        try:
            yield turn
        finally:
            _current.reset(token)
            running = self._turns.get(thread, [])
            if turn in running:
                running.remove(turn)
            if not running:
                self._turns.pop(thread, None)
            await turn.session.aclose()

    def running(self, thread: ThreadKey) -> tuple[ActiveTurn, ...]:
        return tuple(self._turns.get(thread, ()))

    def __len__(self) -> int:
        return sum(len(turns) for turns in self._turns.values())

    def request_stop(self, thread: ThreadKey, by: SlackUser, *, streaming_ts: tuple[str, ...] = ()) -> StopOutcome:
        """A person pressed Stop in ``thread``: cancel every turn there they may stop. Idempotent — a
        redelivered Stop finds the turns already stopped and changes nothing."""
        running = self.running(thread)
        if not running:
            return StopOutcome.NOTHING_RUNNING
        allowed = [turn for turn in running if self._allowed(turn, by)]
        if not allowed:
            return StopOutcome.NOT_ALLOWED
        request = StopRequest(by=by, streaming_ts=streaming_ts)
        for turn in allowed:
            turn._request_stop(request)
        return StopOutcome.STOPPED

    def _allowed(self, turn: ActiveTurn, by: SlackUser) -> bool:
        try:
            return bool(self.policy(turn, by))
        except Exception:
            logger.exception("Slack: the stop policy failed — refusing the stop")
            return False


async def run_cancellable(turn: ActiveTurn, work: Awaitable[None]) -> None:
    """Run ``work`` as a child task the turn's stop can cancel, and wait for it.

    A stop cancels the child, never the caller: the caller's ``finally`` (closing the session) runs
    on an uncancelled task, and a stop that ends the work is a normal return. A cancellation of the
    caller — a shutdown drain — is passed on to the child, waited out, and re-raised."""
    child = asyncio.ensure_future(work)
    turn.cancel_work = child.cancel
    try:
        await asyncio.wait({child})
    except asyncio.CancelledError:
        child.cancel()
        await asyncio.gather(child, return_exceptions=True)
        raise
    if child.cancelled():
        if not turn.stopped:
            # Cancelled by something other than a stop — not ours to swallow.
            raise asyncio.CancelledError
        return
    child.result()


_SLACK_MARKUP = re.compile(r"<([@#!])([^>|]*)(?:\|([^>]*))?>|<([^>|]+)(?:\|([^>]*))?>")
#: A link's scheme and an emoji shortcode: neither reads well in a title (Slack shows ``:`` as ``_``).
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_EMOJI = re.compile(r":[a-z0-9_+-]+:")


def session_title(text: str, *, limit: int = TITLE_CHARS, names: dict[str, str] | None = None) -> str | None:
    """A session title from the message that started the thread: Slack's markup reduced to what a
    person reads (a link's label or its address without the scheme, a channel's or person's name; a
    mention without one, and emoji codes, dropped),
    whitespace collapsed, and cut at a word near ``limit``. ``names`` labels the channel and user ids
    Slack sent without one. ``None`` when nothing readable is left."""

    def readable(match: re.Match) -> str:
        sigil, _target, label, url, url_label = match.groups()
        label = label or (names or {}).get(_target or "")
        if sigil == "@":
            return f"@{label}" if label else ""
        if sigil == "!":
            return label or ""
        if sigil == "#":
            return label or ""
        return url_label or _SCHEME.sub("", url or "")

    plain = " ".join(_EMOJI.sub("", _SLACK_MARKUP.sub(readable, text)).split())
    if not plain:
        return None
    if len(plain) <= limit:
        return plain
    cut = plain[: limit - 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip() + "…"


#: How many unnamed mentions a title looks up: a title is short, so more would only cost Slack calls.
_MAX_TITLE_NAMES = 5
#: A channel or user mention Slack sent without its name.
_UNLABELLED = re.compile(r"<([#@])([CGUW][A-Z0-9]+)\|?>")


async def mention_names(client: Any, text: str, *, skip: str | None = None) -> dict[str, str]:
    """The names of the channels and people ``text`` mentions without one (Slack sends ``<#C123|>``),
    for :func:`session_title` — asked at once, best-effort: what Slack does not answer stays unnamed,
    and so does ``skip`` (the bot's own id: a title never starts with its mention)."""

    async def name_of(sigil: str, target: str) -> str | None:
        try:
            if sigil == "#":
                answer = await client.web.conversations_info(channel=target)
                return (answer.get("channel") or {}).get("name")
            answer = await client.web.users_info(user=target)
            user = answer.get("user") or {}
            return (user.get("profile") or {}).get("display_name") or user.get("real_name") or user.get("name")
        except Exception:
            return None

    found = {(sigil, target) for sigil, target in _UNLABELLED.findall(text or "") if target != skip}
    wanted = sorted(found)[:_MAX_TITLE_NAMES]
    answers = await asyncio.gather(*(name_of(sigil, target) for sigil, target in wanted))
    return {target: str(name) for (_, target), name in zip(wanted, answers, strict=True) if name}
