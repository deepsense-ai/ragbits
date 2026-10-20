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
(ADR 0020), e.g. ``connections.required``.
"""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import CustomEvent

from .._brand import EVENT_NAMESPACE

logger = logging.getLogger("serve")

#: CUSTOM-event namespaces only core may emit (ADR 0001): the wire's and the runtime's own.
RESERVED_PREFIXES = (f"{EVENT_NAMESPACE}.",)


@dataclass
class TurnEvents:
    """One turn's outbox: the events agent code emitted that the runtime has not streamed yet."""

    items: list[CustomEvent] = field(default_factory=list)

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
    outbox.items.append(CustomEvent(name=name, value=value))
    return True


__all__ = ["RESERVED_PREFIXES", "TurnEvents", "emit_event", "reset_turn_events", "set_turn_events"]
