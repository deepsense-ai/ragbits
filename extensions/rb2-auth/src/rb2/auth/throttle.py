"""Failed-login throttling for the local `password` provider: a fixed window, in this process.

**What this is not.** It is per-instance by decision, not by oversight (ADR 0047), and a project can
be running several at once — a deployment revision keeps the previous cohort serving while the new
one comes up (ADR 0025) — so an attacker who can reach more than one instance gets the limit once
per instance. It is also lost on restart. Both are accepted here rather than papered over: the
durable, project-wide version of this counter is a write on every failed login, which is a far
better denial-of-service lever than the one it closes. What this *does* buy is the thing that
actually matters against a stolen username list — an online guessing rate low enough that argon2id's
cost dominates, on the instance the guesser found.

Two independent windows, because they answer different questions and a single one would trade the
answers against each other. The **per-username** window bounds guessing at one account from
anywhere, which is the attack a leaked user list enables. The **per-IP** window bounds spraying one
password across many accounts from one place, which the username window cannot see at all since each
account is only tried once.

A blocked username is *not* an account lockout: the window expires on its own, so a user who fat-
fingers their password five times waits, rather than needing an administrator. That is deliberate —
a durable lockout keyed on a username an attacker chooses is itself the denial of service.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

#: Failed attempts tolerated per username before the window closes. Generous enough that a real
#: person retyping a password does not hit it, small enough that argon2id's ~50 ms makes the
#: remaining rate useless for guessing.
USERNAME_LIMIT = 10

#: Per source address. Higher than the username limit because one address legitimately carries many
#: users — an office behind one NAT, or every request when the launcher proxies onto one origin.
ADDRESS_LIMIT = 50

#: How long a closed window stays closed, and the width of the window itself.
WINDOW_SECONDS = 300


@dataclass
class _Window:
    started_at: float
    failures: int


@dataclass
class LoginThrottle:
    """Fixed-window failure counters, keyed independently by username and by source address.

    Not thread-safe and does not need to be: every caller is a coroutine on one event loop, and
    nothing here awaits, so a check-and-increment cannot interleave. Running the app across worker
    processes gives each its own counter — the same per-instance caveat the module docstring
    records, one level down.
    """

    limit: int
    window_seconds: int = WINDOW_SECONDS
    _windows: dict[str, _Window] = field(default_factory=dict)

    def blocked(self, key: str, *, now: float | None = None) -> bool:
        """Whether ``key`` has spent its window. Pure — call it before doing any verification work."""
        now = time.monotonic() if now is None else now
        window = self._live_window(key, now)
        return window is not None and window.failures >= self.limit

    def record_failure(self, key: str, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        window = self._live_window(key, now)
        if window is None:
            self._windows[key] = _Window(started_at=now, failures=1)
        else:
            window.failures += 1
        self._evict_expired(now)

    def clear(self, key: str) -> None:
        """Forget ``key``'s failures — called on a successful login, so a user who eventually gets
        their password right does not stay one typo away from a wait."""
        self._windows.pop(key, None)

    def _live_window(self, key: str, now: float) -> _Window | None:
        window = self._windows.get(key)
        if window is None:
            return None
        if now - window.started_at >= self.window_seconds:
            del self._windows[key]
            return None
        return window

    def _evict_expired(self, now: float) -> None:
        """Drop windows that have aged out.

        Runs on failure only, which is the sole path that can grow the dict, so the map stays
        bounded by the failures actually arriving within one window rather than by every username
        and address ever seen. Without it the counters are an unbounded, attacker-controlled map —
        a slow memory leak reachable from an unauthenticated route, which is the more interesting
        vulnerability than the guessing this class exists to stop.
        """
        expired = [key for key, window in self._windows.items() if now - window.started_at >= self.window_seconds]
        for key in expired:
            del self._windows[key]


@dataclass
class LoginThrottles:
    """The pair of windows a login is checked against, held for the app's lifetime."""

    by_username: LoginThrottle = field(default_factory=lambda: LoginThrottle(limit=USERNAME_LIMIT))
    by_address: LoginThrottle = field(default_factory=lambda: LoginThrottle(limit=ADDRESS_LIMIT))

    def blocked(self, *, username: str, address: str | None) -> bool:
        if self.by_username.blocked(username):
            return True
        return address is not None and self.by_address.blocked(address)

    def record_failure(self, *, username: str, address: str | None) -> None:
        self.by_username.record_failure(username)
        if address is not None:
            self.by_address.record_failure(address)

    def record_success(self, *, username: str, address: str | None) -> None:
        """Clear the username's window, and **only** the username's.

        The address window deliberately survives one success: a spray that finds a single valid
        password out of a hundred tries would otherwise reset the very counter that was tracking
        it, and the ninety-nine failures around it are the signal.
        """
        self.by_username.clear(username)
