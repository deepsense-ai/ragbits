"""The HTTP end of the request caps: a spent window becomes a 429 with a ``Retry-After``.

The counting itself is :mod:`rb2.core.limits`, which is framework-free like everything under
``rb2.core``. What lives here is the one piece that cannot be — the ``HTTPException`` — mirroring
how :mod:`rb2.serve.identity` carries the FastAPI half of the identity seam.

A cap is checked in the route (or in a router-level dependency), never in middleware: middleware
cannot see the resolved :class:`~rb2.core.principal.Principal` without re-running provider
resolution, and the serve layer already keeps the ``/agui`` body cap out of middleware for a
related reason (see :mod:`rb2.web`).
"""

from __future__ import annotations

from fastapi import HTTPException

from rb2.core.limits import FixedWindowLimit
from rb2.core.principal import Principal

__all__ = ["FixedWindowLimit", "enforce_cap", "principal_key"]


def principal_key(principal: Principal) -> str:
    """The counter key for a per-user cap: the caller, scoped to their tenant.

    Tenant-scoped because ``user_id`` is only unique inside one, and two tenants sharing a window
    would let either exhaust the other's allowance.
    """
    return f"{principal.tenant_key}/{principal.user_id}"


def enforce_cap(limit: FixedWindowLimit, key: str, *, detail: str) -> None:
    """Spend one unit of ``key``'s allowance, or raise 429.

    ``Retry-After`` is the seconds actually left in the window rather than a fixed hour, so a client
    that honours it comes back when the window has really reset instead of waiting out a full period
    it mostly already spent.
    """
    retry_after = limit.check(key)
    if retry_after:
        raise HTTPException(status_code=429, detail=detail, headers={"Retry-After": str(retry_after)})
