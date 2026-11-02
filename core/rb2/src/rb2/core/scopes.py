"""The scope seam: what a caller may reach, asked without core — or any other extension — knowing
how it is decided.

A **scope** is the unit an application gates on (ADR 0103): a name and a description in a catalog
the application declares, held by a principal through the roles and grants an administrator gave
them. `rb2-permissions` owns that model — the catalog, the role mappings, the grants, the deny
rule and the store behind them — and nothing here reimplements any of it.

What lives here is the **shape** the extensions meet in, and nothing else:

- :data:`TURN_SLOT` and :func:`scopes_of` — where a turn's scopes are published, and how a
  capability provider reads them.
- :class:`ScopeSource` and :func:`held_scopes` — how a *route* asks the same question of the
  request it is serving.
- :func:`valid_scope_id` — the one spelling rule, so an extension deriving a scope id from its own
  vocabulary derives one the catalog will accept.
- :class:`ScopeGrants` and :func:`grant_user_scopes` — the one write a sign-in may ask of the
  source: "this person holds these scopes directly". The developer sign-in (ADR 0167) is the
  caller; it carries the scopes a developer picked without importing whoever stores them.
- :class:`ScopeAdministration` and :class:`DirectScopes` — what an administrator's surface outside
  the source's own pages reads and edits for one account: its direct grants and direct denies, each
  kept apart from the other and from what the account's roles confer, and the role names the source
  knows. A shared location's access in the console (ADR 0198) is the caller.
- :class:`AccountAuthority` and :func:`apply_account_authority` — what Ragbits records about a
  person's account and the step that holds every identity walk to it (ADR 0222).

It exists because ADR 0074 deferred exactly this and ADR 0103 built the half it was waiting for.
A connection knows it is gated and a skill knows it is restricted, but neither may import the
identity or permissions extension — an extension reaching into another's vocabulary is a
dependency the packaging refuses (``lint-imports``), and the alternative, each of them keeping its
own copy of the slot key and the id rule, is how two spellings of one name come to be. So core
declares the seam and stays inert: nothing here decides who may reach what.

**At most one installed extension fills it**, exactly as :attr:`~rb2.core.extension.Extension.identity`
works and for the same reason — two answers to "what does this caller hold" is not a precedence
problem to solve but a boot error to refuse.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from rb2.db import Database

    from .identity import IdentityOutcome
    from .principal import Principal

logger = logging.getLogger("serve")

__all__ = [
    "SCOPE_ID_MAX_CHARS",
    "SCOPE_ID_PATTERN",
    "AccountAccess",
    "AccountAuthority",
    "DirectScopes",
    "ScopeAdministration",
    "ScopeExplanation",
    "ScopeGrants",
    "ScopeProvenance",
    "ScopeSource",
    "TURN_SLOT",
    "apply_account_authority",
    "grant_user_scopes",
    "held_scopes",
    "resolve_scopes",
    "scopes_of",
    "valid_scope_id",
]

#: Where the scopes of the turn being served are published: ``ctx.extras[TURN_SLOT]``, a mapping
#: carrying at least ``{"scopes": [...]}``. Spelled here rather than in each reader, because the
#: writer and every reader have to agree and a slot nobody can mistype is the point of a constant.
#: It is the permissions extension's own id, which is what makes the two ends agree by construction.
TURN_SLOT = "permissions"

#: What a scope id may look like: a lower-case name, optionally qualified (``reports:read``,
#: ``connections:google-calendar``). The rule the catalog enforces, published here so an extension
#: deriving an id from a connection's or a skill's own name can refuse a bad one **where it was
#: chosen** rather than three frames deep in somebody else's boot.
SCOPE_ID_PATTERN = re.compile(r"[a-z][a-z0-9_.-]*(:[a-z0-9_.-]+)*\Z")
SCOPE_ID_MAX_CHARS = 64


def valid_scope_id(candidate: object) -> bool:
    """Whether ``candidate`` is a well-formed scope id."""
    return (
        isinstance(candidate, str)
        and 0 < len(candidate) <= SCOPE_ID_MAX_CHARS
        and SCOPE_ID_PATTERN.fullmatch(candidate) is not None
    )


def scopes_of(ctx: Any) -> frozenset[str] | None:
    """The scopes published for this turn, or ``None`` when nothing published any.

    ``None`` and *no scopes* are kept apart deliberately: ``None`` means the question was never
    answered — the permissions extension is not installed, or this agent's roster skipped it, or
    its read failed — while an empty set means it was answered and this caller holds nothing.

    A gate must treat both as "holds nothing" and withhold. The distinction is for whoever wants to
    *say* which happened: "you have not been granted this" and "this deployment cannot tell who has
    been granted anything" are different sentences to put in front of an operator.
    """
    slot = getattr(ctx, "extras", {}).get(TURN_SLOT)
    scopes = slot.get("scopes") if isinstance(slot, dict) else None
    if not isinstance(scopes, list):
        return None
    return frozenset(scope for scope in scopes if isinstance(scope, str))


@runtime_checkable
class ScopeSource(Protocol):
    """What an extension contributes when it decides scopes: one question, asked per request.

    Deliberately not a store, a catalog or a rule — only the answer. Whatever caching, combining
    or refusing goes into it is the contributing extension's business, and core neither knows nor
    can influence it.
    """

    async def scopes_for(self, principal: Principal, db: Database) -> frozenset[str]:
        """Every scope ``principal`` holds right now, read against ``db``."""
        ...


@runtime_checkable
class ScopeGrants(Protocol):
    """A scope source that can also record what one person holds directly (ADR 0167).

    Optional, and separate from :class:`ScopeSource` on purpose: answering "what does this caller
    hold" is every source's job, recording a grant is only the job of one that keeps grants.
    """

    async def set_user_grants(self, tenant_key: str, user_id: str, scopes: Sequence[str], db: Database) -> None:
        """Make ``scopes`` the scopes ``user_id`` holds directly in ``tenant_key``, replacing any
        direct grant or deny recorded before. Raises ``ValueError`` for a scope the source does not
        know."""
        ...


@dataclass(frozen=True)
class AccountAccess:
    """What one person's account is allowed to be in a project, as Ragbits records it (ADR 0222): the
    roles assigned to it, whether it is disabled, and until when it stands. ``provisioned`` false is
    "nothing recorded": the identity contributor's own roles still apply and the rest is defaults.
    ``source`` says who wrote the row (``console``, or what an application's provisioning named)."""

    roles: tuple[str, ...] = ()
    disabled: bool = False
    provisioned: bool = False
    expires_at: str | None = None
    source: str | None = None

    def expired(self, now: datetime | None = None) -> bool:
        """Whether ``expires_at`` has passed. Evaluated, never swept; an unreadable stamp counts as
        passed, because the row is the authority and a row nobody can read admits nobody."""
        if self.expires_at is None:
            return False
        try:
            at = datetime.fromisoformat(self.expires_at)
        except ValueError:
            return True
        at = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
        return at <= (now or datetime.now(timezone.utc))

    def active(self, now: datetime | None = None) -> bool:
        """Whether this row admits its account right now."""
        return not self.disabled and not self.expired(now)


@runtime_checkable
class AccountAuthority(Protocol):
    """A scope source that also records who an account *is* to the project (ADR 0222) — optional.

    The one store every path reads: a browser, an MCP bearer, a Slack message, a scheduled run. All
    of them run in the project with no launcher in the path, so the record lives in the project's
    database and is read uncached on every admission; a console edit is in force on the next one.
    """

    async def account_access(self, tenant_key: str, user_id: str, db: Database) -> AccountAccess:
        """The account's recorded access, ``provisioned`` false when there is none."""
        ...

    async def provision_account(
        self, tenant_key: str, user_id: str, roles: Sequence[str], source: str, db: Database
    ) -> AccountAccess:
        """Record ``roles`` for an account that has no record, atomically, and answer what is recorded
        after. An account that has one is answered exactly as it is: an operator's decision is never
        overwritten by provisioning. ``ValueError`` for a malformed role, with nothing written."""
        ...


async def apply_account_authority(source: Any, outcome: IdentityOutcome, db: Database) -> IdentityOutcome:
    """Hold a resolved person to what Ragbits records about them (ADR 0222) — the last step of every
    identity walk, whoever contributed the identity.

    No record leaves the outcome as the contributor decided it, which is what keeps an application
    that never provisioned anything working as before. A disabled or expired record refuses; a live
    one's roles replace the principal's. A read that fails refuses too: the record is the authority,
    so an answer without it would be a guess. A service account's roles and disabled bit are its
    identity contributor's, read per message already (ADR 0220), and the no-auth principal has no
    account to record.
    """
    from .identity import Rejected, Resolved  # `principal` reaches this module first

    if not isinstance(outcome, Resolved) or not isinstance(source, AccountAuthority):
        return outcome
    principal = outcome.principal
    if principal.anonymous or principal.is_service_account:
        return outcome
    try:
        access = await source.account_access(principal.tenant_key, principal.user_id, db)
    except Exception:
        logger.exception("could not read the account's recorded access — refusing it")
        return Rejected("Could not verify your access right now — please retry.", status_code=503)
    if not access.provisioned:
        return outcome
    if not access.active():
        return Rejected("User access is disabled", status_code=403)
    roles = list(access.roles)
    # What the contributor copied into `groups` from the roles it believed goes with them: a role an
    # operator took away must not linger where an agent reads roles from.
    groups = sorted((set(principal.groups) - set(principal.roles)) | set(roles))
    return Resolved(replace(principal, roles=roles, groups=groups))


@dataclass(frozen=True)
class ScopeProvenance:
    """Where one scope an account holds — or is denied — comes from, as the source itself decided it
    (ADR 0209): ``sources`` such as ``"role slack-location"`` or ``"direct grant"``, and whether a deny
    withholds it. Reading only; never an input to a decision."""

    scope: str
    sources: tuple[str, ...] = ()
    denied: bool = False


@runtime_checkable
class ScopeExplanation(Protocol):
    """A scope source that can say *why* an account holds what it holds — optional, like
    :class:`ScopeAdministration` (ADR 0209). Only the source knows its own rule: a caller never
    reconstructs one from :meth:`ScopeSource.scopes_for` answers to other questions. A source without
    it leaves provenance unknown; what is held in effect is still ``scopes_for``'s answer."""

    async def explain_scopes(self, principal: Principal, db: Database) -> Sequence[ScopeProvenance]:
        """One entry per scope ``principal`` holds or is directly denied, from this source's own
        role mappings, grants and denies."""
        ...


@dataclass(frozen=True)
class DirectScopes:
    """What one account holds *directly*, beside its roles: the scopes granted to it and the scopes
    denied to it (a deny wins over a grant and over every role). Never what the account holds in
    effect — that is :meth:`ScopeSource.scopes_for`, and it cannot be taken apart into these again."""

    granted: frozenset[str] = frozenset()
    denied: frozenset[str] = frozenset()


@runtime_checkable
class ScopeAdministration(Protocol):
    """A scope source an administrator's surface can read and edit one account's direct scopes
    through, outside the source's own pages — optional, like :class:`ScopeGrants`.

    The two halves are separate on purpose: an editor that changes the grants must not touch the
    denies, and none may rebuild either from what the account holds in effect."""

    async def direct_scopes(self, tenant_key: str, user_id: str, db: Database) -> DirectScopes:
        """The account's direct grants and denies — both empty when nothing was ever recorded."""
        ...

    async def update_direct_scopes(
        self,
        tenant_key: str,
        user_id: str,
        db: Database,
        *,
        granted: Sequence[str] | None = None,
        denied: Sequence[str] | None = None,
    ) -> DirectScopes:
        """Replace the halves given and keep the halves left ``None``, in one transaction, and
        answer what is recorded after. ``ValueError`` — and nothing written — for a scope the source
        does not know or one both granted and denied."""
        ...

    async def role_names(self, tenant_key: str, db: Database) -> frozenset[str]:
        """Every role this source knows in ``tenant_key`` — declared or mapped there: the roles that
        can confer anything."""
        ...


async def grant_user_scopes(app: Any, *, tenant_key: str, user_id: str, scopes: Sequence[str]) -> bool:
    """Record ``scopes`` as ``user_id``'s direct grants through this app's scope source.

    ``False`` when nothing could record them — no source is installed, or the one installed keeps
    no grants — so the caller decides whether that is a refusal. A source's ``ValueError`` (a scope
    it does not know) propagates.
    """
    source = getattr(app.state, "scope_source", None)
    if not isinstance(source, ScopeGrants):
        return False
    await source.set_user_grants(tenant_key, user_id, scopes, app.state.db)
    return True


def resolve_scopes(extensions: Any) -> Any:
    """The one scope source among these extensions, or ``None`` when none contributes.

    Two contributors is a boot error rather than a precedence scheme, the same rule
    :func:`rb2.core.extension.resolve_identity` states: two answers to "what does this caller
    hold" would make authorization depend on which extension happened to load first.
    """
    contributors = [(name, ext) for name, ext in extensions.items() if getattr(ext, "scope_source", None) is not None]
    if not contributors:
        return None
    if len(contributors) > 1:
        named = ", ".join(sorted(name for name, _ in contributors))
        raise ValueError(f"more than one installed extension decides scopes: {named}")
    return contributors[0][1].scope_source()


async def held_scopes(app: Any, principal: Principal | None) -> frozenset[str] | None:
    """What ``principal`` holds, asked of whatever extension answers for this app.

    ``None`` when nothing does — the same three-valued reading :func:`scopes_of` documents, on the
    request path. An unidentified caller holds nothing and is answered with the empty set rather
    than ``None``: the question *was* answerable, and the answer is that nobody was asking.

    A source that raises is reported as ``None`` rather than allowed to escape: a gate reading it
    withholds, which is the fail-closed direction, and a route that would otherwise 500 keeps
    serving the parts of its answer that do not depend on a scope.
    """
    source = getattr(app.state, "scope_source", None)
    if source is None:
        return None
    if principal is None:
        return frozenset()
    try:
        return await source.scopes_for(principal, app.state.db)
    except Exception:  # pragma: no cover - defensive; the source logs its own failures
        logger.exception("the scope source could not answer — this caller is treated as holding none")
        return None
