"""Per-caller request caps: a fixed window, in this process.

The shape is deliberately the one ``rb2.auth.throttle`` already uses for failed logins, and it
carries the same caveats by decision rather than by oversight. The counters are **per instance**
(ADR 0025 gives every instance its own OS-locked database and cohort-sticky routing, and a
deployment revision keeps the previous cohort serving), so a caller reaching two instances gets the
limit twice; they are lost on restart. Both are accepted, for the reason ADR 0047 already records
about login throttling: the durable, project-wide version of this counter is a database write on
every request, and on the routes this guards — one of which exists to stop *write amplification* —
that cure is the disease.

What a cap here does buy is a ceiling on what a single authenticated principal (or, for the sign-in
mint, a single source address) can spend of somebody else's money, table space or provider quota
between now and the top of the hour. That is the whole claim. It is a cost bound, not a security
boundary: ownership and tenancy checks are elsewhere and are not relaxed by anything here.

Every cap is env-driven and ``0`` disables it — see :mod:`rb2.core.config` for the knobs and
:mod:`rb2.serve.limits` for the 429 the serving layer turns a refusal into.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

#: The window every cap in the app is expressed over. One hour, because that is the unit the
#: existing bug-report cap is written in (``RAGBITS_BUG_REPORTS_PER_HOUR``, ADR 0016) and a second
#: unit would mean every knob's name had to carry its own period.
HOUR_SECONDS = 3600


@dataclass
class _Window:
    started_at: float
    spent: int


@dataclass
class FixedWindowLimit:
    """A fixed-window request counter, keyed by whatever the caller decides identifies a caller.

    Fixed rather than rolling: a rolling window has to remember every request's timestamp, and the
    map is keyed on something a caller supplies. The cost of the simpler structure is the usual
    fixed-window edge — up to ``2 × limit`` requests across a window boundary — which is
    immaterial for a cap sized to be invisible to real use.

    Not thread-safe, and does not need to be: every caller is a coroutine on one event loop and
    :meth:`check` does not await, so a check-and-increment cannot interleave. Never call it from a
    worker thread.
    """

    #: The cap itself, or the config reader that answers it. A callable is the usual case: every
    #: knob in this project is read at use time, not at import or boot, so an operator's change
    #: takes effect on the next request (and a test can set the variable after the app exists).
    limit: int | Callable[[], int]
    window_seconds: int = HOUR_SECONDS
    _windows: dict[str, _Window] = field(default_factory=dict)

    def check(self, key: str, *, now: float | None = None) -> int:
        """Spend one unit of ``key``'s allowance. Returns ``0`` when the request may proceed, or the
        whole seconds until the window resets when it may not.

        Counting happens here, so a refused request costs its caller nothing further and does not
        extend its own window — the refusal is not itself an attempt. A limit of ``0`` disables the
        cap entirely: no counting, no map growth, nothing to reset.
        """
        limit = self.limit() if callable(self.limit) else self.limit
        if limit <= 0:
            return 0
        now = time.monotonic() if now is None else now
        window = self._live_window(key, now)
        if window is None:
            self._evict_expired(now)
            self._windows[key] = _Window(started_at=now, spent=1)
            return 0
        if window.spent >= limit:
            # Rounded up and floored at 1: a `Retry-After: 0` invites an immediate retry that is
            # certain to be refused again, and the honest answer is never zero — the window is,
            # by definition, not over yet.
            remaining = self.window_seconds - (now - window.started_at)
            return max(1, min(self.window_seconds, math.ceil(remaining)))
        window.spent += 1
        return 0

    def refund(self, key: str, *, now: float | None = None) -> None:
        """Give back one unit :meth:`check` spent for ``key`` — for a request that was counted and
        then turned away before it cost anything (a turn the conversation's busy gate refused). A
        no-op when ``key`` has no live window, so a refund can never open a window or go negative."""
        now = time.monotonic() if now is None else now
        window = self._live_window(key, now)
        if window is not None and window.spent > 0:
            window.spent -= 1

    def clear(self) -> None:
        """Forget every window. For tests and for an app that rebuilds its routes in-process."""
        self._windows.clear()

    def _live_window(self, key: str, now: float) -> _Window | None:
        window = self._windows.get(key)
        if window is None:
            return None
        if now - window.started_at >= self.window_seconds:
            del self._windows[key]
            return None
        return window

    def _evict_expired(self, now: float) -> None:
        """Drop aged-out windows, on the one path that can grow the map.

        Without this the counters are an unbounded map keyed by user id or source address, both
        supplied by the caller — a slow memory leak reachable from a route, which would be a more
        interesting vulnerability than the flooding this class exists to bound.
        """
        expired = [key for key, window in self._windows.items() if now - window.started_at >= self.window_seconds]
        for key in expired:
            del self._windows[key]
