"""A seam for watching the store's lifecycle events, and nothing more (T20).

``rb2.db`` is the lowest layer in the tree: it may not import ``ragbits``, it has no metrics
facility of its own, and giving it one would put a monitoring opinion underneath every other
module. What it *does* have is the only view of the facts an operator most needs during the
storage migration — how long a writer waited for the guard, whether a conversation claim was
granted, refused or refused for want of a connection, how much of each connection budget is lent
out. Those facts are emitted here as plain events; :mod:`rb2.host.observability` is what turns
them into metrics, and a deployment with its own collector can subscribe instead.

**Nothing here may break a write.** :func:`emit` never raises: an observer that fails is logged
once and the store carries on. An observer runs on the calling thread, inside the acquire or
release path it is reporting on, so it must be cheap — increment a counter, not write a file.

The event names and their fields are a *closed vocabulary*, listed below and asserted in the
tests, because the module that bridges them declares one bounded metric label per value. No event
carries a tenant, a conversation id, a principal or a DSN: an observer sees how the store behaved,
never whose data it was behaving on.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

logger = logging.getLogger("rb2.db.observe")

#: A pooled connection was asked for. ``pool`` (``transaction`` | ``claim``), ``wait_s``,
#: ``reused`` (bool), ``outcome`` (``acquired`` | ``exhausted``).
POOL_ACQUIRE = "pool.acquire"

#: The current shape of one pool: ``pool``, ``size``, ``total``, ``idle``.
POOL_STATE = "pool.state"

#: A write transaction waited for the schema-wide writer guard: ``wait_s``, ``backend``.
WRITE_GUARD = "write.guard"

#: A conversation claim was attempted: ``outcome`` (``granted`` | ``busy`` | ``budget_exhausted``
#: | ``error``), ``wait_s``, ``backend``.
CLAIM_ATTEMPT = "claim.attempt"

#: A claim's session went back, or did not: ``reused`` (bool), ``backend``.
CLAIM_RELEASE = "claim.release"

#: A transaction finished: ``mode`` (``read`` | ``write``), ``outcome`` (``commit`` | ``abort`` |
#: ``error``), ``seconds``, ``backend``.
TXN_FINISH = "txn.finish"

#: Every event this module emits. The bridge declares its metric labels from exactly this list.
EVENTS = (POOL_ACQUIRE, POOL_STATE, WRITE_GUARD, CLAIM_ATTEMPT, CLAIM_RELEASE, TXN_FINISH)

Observer = Callable[[str, Mapping[str, Any]], None]

_lock = threading.Lock()
_observers: list[Observer] = []
_complained: set[int] = set()


def add_observer(observer: Observer) -> Callable[[], None]:
    """Subscribe, and get back the function that unsubscribes. Subscribing twice is two calls."""
    with _lock:
        _observers.append(observer)

    def remove() -> None:
        with _lock:
            if observer in _observers:
                _observers.remove(observer)

    return remove


def clear_observers() -> None:
    """Forget every observer — the teardown a test needs and a process restart gets for free."""
    with _lock:
        _observers.clear()
        _complained.clear()


def observed() -> bool:
    """Whether anything is listening. Lets a caller skip building an event nobody will read."""
    return bool(_observers)


def emit(event: str, **fields: Any) -> None:
    """Report one event. Never raises, whatever the observers do."""
    with _lock:
        observers = list(_observers)
    for observer in observers:
        try:
            observer(event, fields)
        except Exception:  # noqa: BLE001 — an observer must never be able to fail a store operation
            key = id(observer)
            with _lock:
                first = key not in _complained
                _complained.add(key)
            if first:
                logger.exception("a rb2.db observer raised on %s; it will not be reported again", event)
