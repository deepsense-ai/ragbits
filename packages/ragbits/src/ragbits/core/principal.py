"""Who a turn is for.

A channel authenticates its own users and **vouches** for the principal it hands core
(@nb/adr/0039): the web channel mints one from a session cookie or an embed bearer token
(``rb2.auth.dependency.get_principal``), a non-browser channel from whatever identity its
surface carries. Core trusts the vouching and enforces tenant isolation below that line — nothing
crosses the tenant boundary regardless of who let the turn in. A plain value object, so that a
channel — or a test — can construct one with no login flow in sight.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Principal:
    """Who a request or turn is for, as resolved by the channel that admitted it.

    ``tenant_key`` is the calling app's ``tenant_id`` for this request — see ``rb2.auth``'s
    ``backends.py`` tenant-key derivation for how the web channel computes it once, at sign-in or
    embed-token mint time.

    ``email_verified`` says whether the identity provider vouched for ``email`` (the same signal
    ``derive_tenant_key`` gates on). Sharing only lets a *verified* email widen access — an
    email-bound invite requires it at redemption — so an unverified or embed-token principal
    (no verified email) cannot claim an invite bound to someone else's address.
    """

    user_id: str
    tenant_key: str
    email: str | None = None
    email_verified: bool = False
    groups: list[str] = field(default_factory=list)
