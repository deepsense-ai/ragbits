"""Who a turn is for.

A plain value object, so that a channel — or a test — can construct one with no login flow in
sight. Who *produces* one is the identity seam's business (:mod:`rb2.core.identity`): an
installed extension contributes the providers, and core walks them without knowing what a session
cookie or a bearer token is (@nb/adr/0045).

Core trusts the resolved principal and enforces tenant isolation below that line — nothing crosses
the tenant boundary regardless of who let the turn in.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Principal:
    """Who a request or turn is for, as resolved by the identity seam.

    ``tenant_key`` is the calling app's ``tenant_id`` for this request — decided once, at sign-in
    or mint time, never re-derived per request from a forwarded claim.

    ``email_verified`` says whether the identity provider vouched for ``email``. Sharing only lets
    a *verified* email widen access — an email-bound invite requires it at redemption — so an
    unverified or embed-token principal cannot claim an invite bound to someone else's address.

    ``anonymous`` marks the synthetic principal the no-auth escape hatch hands out
    (:class:`rb2.core.identity.NoAuthProvider`). It travels **on the value** rather than being
    re-read from the environment at each call site, which is what lets ownership checks relax for a
    dev principal without a process-global switch deciding it for every request in the process.
    Anything that needs a real person — sharing, invite redemption — refuses an anonymous principal.
    """

    user_id: str
    tenant_key: str
    email: str | None = None
    email_verified: bool = False
    groups: list[str] = field(default_factory=list)
    anonymous: bool = False
