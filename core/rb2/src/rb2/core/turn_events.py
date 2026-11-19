"""Turn events: CUSTOM events agent code adds to the turn it is running in (ADR 0176).

A tool that wants the client to show something beside its result, such as a card asking the user
to connect a service, has no handle on the turn's stream: it runs inside an adapter, several frames
below the loop that iterates the adapter's events. :func:`emit_event` is its way in. The event is
put on a per-turn outbox held in a ``ContextVar`` the runtime installs around the adapter stream,
and the runtime takes it off again before it handles the next event the adapter yields. So it lands
in the turn's stream after the event in flight when the tool ran and always before
``RUN_FINISHED``. It is written to the turn's event log like any streamed event, and a replay shows
it again.

The runtime drains the outbox, not each adapter. :func:`rb2.core.artifacts.drain_artifacts` is
called by every adapter before its ``RUN_FINISHED``, which is right for an artifact (its bytes have
to be stored first) and is four call sites to keep in step. A plain event needs no storage, so the
one loop every adapter's events pass through carries it, and an adapter written tomorrow gets it
without a line of its own.

Names under ``ragbits.*`` are refused: they are core's (ADR 0001), and a tool
emitting one would be speaking for the runtime. An extension names its events after its own id
(ADR 0020), e.g. ``connections.required``. Core itself adds reserved events the same way through
:func:`emit_core_event` — a sub-agent's run, wrapped in ``ragbits.subagent`` (ADR 0244).

**The outbox is drained while a tool is still running** (ADR 0244). Draining only ahead of the
adapter's next event meant everything a tool emitted reached the browser in one burst when the tool
returned — fine for a connect card, useless for a sub-agent whose whole point is to be watched while
it works. :func:`wake_on_push` hands the runtime an ``asyncio.Event`` set on every push, from any
thread, and the runtime streams the outbox from a flusher task while the adapter is busy. The
adapter itself is iterated exactly as before, in the runtime's task, so its pacing, its context
and its teardown are unchanged.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import CustomEvent

from .._brand import EVENT_NAMESPACE

logger = logging.getLogger("serve")

#: CUSTOM-event namespaces only core may emit (ADR 0001): the wire's, which is also the package's.
RESERVED_PREFIXES = (f"{EVENT_NAMESPACE}.",)


@dataclass
class TurnEvents:
    """One turn's outbox: the events agent code emitted that the runtime has not streamed yet.

    ``thread_id`` and ``run_id`` are the turn's, for an event that names the run it belongs to (a
    sub-agent's ``RUN_STARTED`` names it as its parent).
    """

    items: list[CustomEvent] = field(default_factory=list)
    thread_id: str = ""
    run_id: str = ""
    #: Called after every push, from whatever thread pushed; installed by :func:`wake_on_push`.
    notify: Callable[[], None] | None = None

    def push(self, event: CustomEvent) -> None:
        """Queue ``event`` and wake whoever streams the turn."""
        self.items.append(event)
        if self.notify is not None:
            self.notify()

    def take(self) -> list[CustomEvent]:
        """Everything emitted so far, in order, leaving the outbox empty."""
        taken, self.items = self.items, []
        return taken


_current: contextvars.ContextVar[TurnEvents | None] = contextvars.ContextVar("ragbits_turn_events", default=None)


def set_turn_events(outbox: TurnEvents) -> contextvars.Token:
    """Install the turn's outbox; pass the token to :func:`reset_turn_events`. Runtime-internal."""
    return _current.set(outbox)


def reset_turn_events(token: contextvars.Token) -> None:
    _current.reset(token)


def emit_event(name: str, value: Any = None) -> bool:
    """Add a CUSTOM event to the turn this code runs in (exported as ``rb2.emit_event``).

    Call it from an agent tool during a served turn. ``value`` must be JSON-serializable: it goes
    on the wire and into the event log as it is. The event reaches the client before the run
    finishes and is replayed with the conversation; a channel with no use for it ignores it.

    Returns whether the event was queued. Outside a served turn there is no stream to add to, so it
    logs a warning and returns ``False``, and the same tool runs unchanged in a script or a test.

    Raises :class:`ValueError` for a name in a reserved namespace (``ragbits.*``).
    """
    if not name or name.startswith(RESERVED_PREFIXES):
        raise ValueError(f"CUSTOM event name {name!r} is empty or in a reserved namespace {RESERVED_PREFIXES}")
    outbox = _current.get()
    if outbox is None:
        logger.warning("emit_event(%r) called outside a served turn, ignored", name)
        return False
    outbox.push(CustomEvent(name=name, value=value))
    return True


def emit_core_event(event: CustomEvent) -> bool:
    """Core's own way into the turn's stream, for a reserved name :func:`emit_event` refuses.

    Not exported: an application or extension speaking a ``ragbits.*`` name would be speaking for the
    runtime. Returns whether there was a turn to add it to.
    """
    outbox = _current.get()
    if outbox is None:
        return False
    outbox.push(event)
    return True


def current_turn_events() -> TurnEvents | None:
    """The running turn's outbox, or ``None`` outside a served turn. Runtime- and core-internal."""
    return _current.get()


def wake_on_push(outbox: TurnEvents) -> asyncio.Event:
    """An event set whenever something is pushed to ``outbox``, from this loop or any thread.

    Installs ``outbox.notify``; a sync tool running on a worker thread wakes the loop through
    ``call_soon_threadsafe``. Already set when the outbox holds something. Runtime-internal.
    """
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    def notify() -> None:
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            ready.set()
        else:
            loop.call_soon_threadsafe(ready.set)

    outbox.notify = notify
    if outbox.items:
        ready.set()
    return ready


__all__ = [
    "RESERVED_PREFIXES",
    "TurnEvents",
    "current_turn_events",
    "emit_core_event",
    "emit_event",
    "reset_turn_events",
    "set_turn_events",
    "wake_on_push",
]
