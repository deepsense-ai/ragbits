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

#: The two kinds of account a principal can be for (ADR 0197). A *person* is one human — what an
#: account always meant, and still the default. A *service account* is a named account that is not a
#: human: the locations assigned to it — shared spaces in a channel's medium, such as Slack channels —
#: execute their turns as it, under its roles, grants, connections and memory, and nothing signs in as it.
PERSON = "person"
SERVICE_ACCOUNT = "service_account"
PRINCIPAL_KINDS = (PERSON, SERVICE_ACCOUNT)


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

    ``kind`` says whether the account behind ``user_id`` is a :data:`PERSON` or a :data:`SERVICE_ACCOUNT`
    (ADR 0197). A location principal carries no ``email``, can hold no session and is never a grantee:
    whoever *spoke* a location's turn is a :class:`Speaker` handed to the turn beside it, never folded
    into the principal — the location's roles, grants, connections and memory are the location's, and a
    person's are unreachable from it.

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
    #: :data:`PERSON` or :data:`SERVICE_ACCOUNT` — written only by the identity contributor that resolved the
    #: account, like ``roles``. Defaulted so every principal built before locations existed is a person.
    kind: str = PERSON

    #: Validated application session, supplied only by the identity provider (ADR 0084).
    #: Distinct from the agent SDK session on TurnContext. Never put in public metadata.
    application_session_id: str | None = field(default=None, repr=False, compare=False)

    #: Project-filtered grants from the launcher; upstream identity groups cannot populate these.
    console_permissions: list[str] = field(default_factory=list)
    console_denies: list[str] = field(default_factory=list)
    console_role: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in PRINCIPAL_KINDS:
            raise ValueError(f"Principal.kind must be one of {PRINCIPAL_KINDS}, got {self.kind!r}")

    @property
    def is_service_account(self) -> bool:
        """Whether this principal is a service account rather than a person (ADR 0220)."""
        return self.kind == SERVICE_ACCOUNT

    def has_console_permission(self, permission: str) -> bool:
        """Whether the launcher's current grants permit this console action."""
        return permits(self.console_permissions, self.console_denies, permission)


@dataclass(frozen=True)
class Speaker:
    """Who spoke a turn, as the channel that carried it names them — kept apart from the principal
    the turn executes as (ADR 0197).

    A location's turn runs as the location; the human who wrote the message is recorded here, on the turn,
    so replay can say who said it and an agent can address them — and nothing about access is ever
    decided from it. ``provider`` and ``subject`` are the channel's authenticated names for the
    person (``slack``, ``<team>:<user>``), workspace-qualified like a linked identity's subject;
    ``name`` is a display name when the channel has one. No account id: the speaker of a location's turn
    need not be linked to anyone, and a linked one is not looked up — the location does not borrow them.
    """

    provider: str
    subject: str
    name: str | None = None

    def __post_init__(self) -> None:
        if not self.provider or not self.subject:
            raise ValueError("a Speaker names the channel's provider and the person's subject")

    def as_record(self) -> dict[str, str]:
        """The speaker as the event log stores it."""
        record = {"provider": self.provider, "subject": self.subject}
        if self.name:
            record["name"] = self.name
        return record
