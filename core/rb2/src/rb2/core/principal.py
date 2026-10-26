"""Who a turn is for.

A plain value object, so that a channel — or a test — can construct one with no login flow in
sight. Who *produces* one is the identity seam's business (:mod:`rb2.core.identity`): an
installed extension contributes the providers, and core walks them without knowing what a session
cookie or a bearer token is (ADR 0039).

Core trusts the resolved principal and enforces tenant isolation below that line — nothing crosses
the tenant boundary regardless of who let the turn in.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .console_permissions import permits


@dataclass
class Principal:
    """Who a request or turn is for, as resolved by the identity seam.

    ``tenant_key`` is the calling app's ``tenant_id`` for this request — decided once, at sign-in
    or mint time, never re-derived per request from a forwarded claim.

    ``email_verified`` says whether the identity provider vouched for ``email``. Sharing only lets
    a *verified* email widen access — a *pending share* is claimed by the first verified sign-in
    asserting its address (ADR 0017) — so an unverified principal, or an embed token carrying no
    address at all, can never take a share addressed to somebody else's address.

    ``anonymous`` marks the synthetic principal the no-auth escape hatch hands out
    (:class:`rb2.core.identity.NoAuthProvider`). It travels **on the value** rather than being
    re-read from the environment at each call site, which is what lets ownership checks relax for a
    dev principal without a process-global switch deciding it for every request in the process.
    Anything that needs a real person — sharing, claiming a pending share — refuses an anonymous
    principal.

    ``groups`` and ``roles`` are two different provenances and only one of them is trustworthy for
    a decision (ADR 0073).

    - ``groups`` is what the *identity provider* said about this person — an OIDC ``groups`` claim,
      a Google Groups lookup. Useful, and entirely outside this deployment's control: whoever
      administers the IdP chooses the names in it.
    - ``roles`` is what *this project's own administrator* recorded against this user, through the
      launcher's access panel. It is written by nothing else, and an identity provider cannot put a
      name into it. Its sole writer is ``rb2.auth.identity._with_project_access``, reading the
      project's ``auth/users`` row.

    A gate therefore reads ``roles`` and never ``groups``: an IdP whose group happens to be spelled
    like one of this project's roles must not thereby confer it. Roles are still *copied into*
    ``groups`` on the way to an agent, which is where they have always arrived — that direction is
    safe, because it cannot put an IdP's name into ``roles``.
    """

    user_id: str
    tenant_key: str
    email: str | None = None
    email_verified: bool = False
    groups: list[str] = field(default_factory=list)
    #: Administrator-assigned, project-local. See the class docstring for why this is separate from
    #: ``groups`` rather than merged into it.
    roles: list[str] = field(default_factory=list)
    anonymous: bool = False

    #: Validated application session, supplied only by the identity provider (ADR 0084).
    #: Distinct from the agent SDK session on TurnContext. Never put in public metadata.
    application_session_id: str | None = field(default=None, repr=False, compare=False)

    #: Project-filtered grants from the launcher; upstream identity groups cannot populate these.
    console_permissions: list[str] = field(default_factory=list)
    console_denies: list[str] = field(default_factory=list)
    console_role: str | None = None

    def has_console_permission(self, permission: str) -> bool:
        """Whether the launcher's current grants permit this console action."""
        return permits(self.console_permissions, self.console_denies, permission)
