"""redb store for scopes, role mappings, per-user assignments and account access. This extension
owns ``permissions/scopes``, ``permissions/role_scopes``, ``permissions/user_scopes`` and
``permissions/account_access``.

Four tables, all keyed by **tenant first** (ADR 0033): a scope catalog, a role mapping, a user
assignment and an account's access are each an administrator's decision about *their* tenant, and an
administrator of one tenant never sees, let alone edits, another's rows.

``account_access`` is the project's one record of who an account is to it (ADR 0222): the roles
assigned to a person, a disabled bit and an expiry, read uncached by every path a person arrives
on. An account with a row is held to the row, whatever its identity contributor believes. An account
with none keeps the contributor's roles, which is how an application that never provisioned anything
keeps working.

The combination rule lives here too, as one pure function (:func:`combine`) that the request
path, the turn path and the routes' lock-out guard all call — three call sites, one rule
(ADR 0103):

    held = (scopes of every role the principal carries) ∪ grants − denies, restricted to the catalog

A **deny wins** over anything a role or a grant confers, and a scope that is not in the catalog is
never held — removing a scope from the catalog is the one revocation that reaches every mapping
and every grant at once, and it does so without touching their rows.

Declared scopes and declared role mappings — the ones ``permissions(...)`` hands over from code — are
*not* rows. They are the application's, live only as long as the code declares them, and are read
straight off :class:`Declarations`. A stored role mapping **replaces** the declared default for
that role rather than adding to it, so the panel shows one list per role and what it shows is what
applies.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext import Principal
from rb2.ext.identity import SCOPE_ID_MAX_CHARS, SCOPE_ID_PATTERN, AccountAccess
from rb2.ext.record import now_utc

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``, the
#: ``ctx.extras`` slot the turn hook fills and the storage module handle all read it from here.
EXTENSION_ID = "permissions"
PERMISSIONS_MODULE = ModuleHandle(EXTENSION_ID)

#: The one scope this extension defines itself: what the admin routes and the panel require. Always
#: in the catalog, so a fresh deployment has something to bootstrap from (see :data:`ADMIN_ROLE`).
ADMIN_SCOPE = "permissions:admin"

#: The role that holds :data:`ADMIN_SCOPE` by default. It is ``rb2-auth``'s administrator role by
#: name — the one an operator assigns from the launcher console — which is what makes the bootstrap
#: an administrator-assigned decision rather than a magic first user. An application may declare a
#: different default with ``permissions(roles=...)``.
ADMIN_ROLE = "admin"

#: What a scope id may look like: a lower-case dotted-or-colon-qualified name (``reports:read``,
#: ``tools.hubspot``). Strict, because an id is a JSON key, a row key and a word in the panel.
#:
#: The rule itself lives in :mod:`rb2.core.scopes`, and is re-exported here under the names this
#: extension has always used. It has to be readable by an extension that *derives* an id from its
#: own vocabulary — a gated connection, a restricted skill — and those may not import this package
#: (ADR 0074's deferred seam, built as ADR 0143); a second copy of the pattern is how the catalog
#: comes to refuse an id the deriving code was happy with.
SCOPE_ID_RE = SCOPE_ID_PATTERN
SCOPE_DESCRIPTION_MAX_CHARS = 500
#: A role name is rb2-auth's (at most 64 characters, non-empty); a user id is whatever the
#: identity provider minted, bounded only so a row key cannot be abused.
ROLE_MAX_CHARS = 64
USER_ID_MAX_CHARS = 200
MAX_ACCOUNT_ROLES = 32
#: A tenant key is an identity provider's answer — a hosted domain, a fixed name — and never a path.
TENANT_MAX_CHARS = 200

# -> {description, created_at}   (custom scopes only — declared ones live in code)
SCOPES = PERMISSIONS_MODULE.table("scopes", key=("tenant_id", "scope_id"))
# -> {scopes: [...], updated_at}
ROLE_SCOPES = PERMISSIONS_MODULE.table("role_scopes", key=("tenant_id", "role"))
# -> {grants: [...], denies: [...], updated_at}
USER_SCOPES = PERMISSIONS_MODULE.table("user_scopes", key=("tenant_id", "user_id"))
# -> {roles: [...], disabled, expires_at, source, created_at, updated_at, updated_by}
ACCOUNT_ACCESS = PERMISSIONS_MODULE.table("account_access", key=("tenant_id", "user_id"))


def _upgrade(view: WriteView, from_version: int) -> None:  # noqa: ARG001 - a new, empty table
    """v1 → v2 adds ``account_access`` and writes nothing: no account gains a row, so every principal
    keeps exactly the roles it had until an operator or an application records otherwise (ADR 0222)."""


SCHEMA = Schema(version=2, tables=[SCOPES, ROLE_SCOPES, USER_SCOPES, ACCOUNT_ACCESS], upgrade=_upgrade)

#: What a console write stamps on the row, against what an application's provisioning named.
CONSOLE_SOURCE = "console"


class PermissionsError(ValueError):
    """A request the store refuses: an unknown scope, a malformed id, an overlap."""


class LockoutError(PermissionsError):
    """A write that would strip the caller of :data:`ADMIN_SCOPE` — refused, so an administrator
    cannot lock themselves (and, on a one-admin deployment, everyone) out of the panel."""


@dataclass(frozen=True)
class Scope:
    """One entry of the catalog. ``declared`` says it comes from code (``permissions(...)``) rather than
    from a row, which is what decides whether the routes may delete it."""

    id: str
    description: str = ""
    declared: bool = False


@dataclass(frozen=True)
class Declarations:
    """What the application handed ``permissions(...)``: its scopes, its default role mappings, the
    role names it wants the console to offer, and the tenants the console administers.
    :data:`ADMIN_SCOPE` and the :data:`ADMIN_ROLE` default are always present, whatever the
    application declared.

    ``tenants`` is what the launcher console's page picks from (ADR 0107): a launcher call carries
    no principal and so no tenant, and the tenant a user signs in under is the identity provider's
    rule, which this extension cannot read. The first one is the default the console opens on.
    An application that declares none administers :func:`rb2.config.default_tenant` — the
    tenant the no-auth escape hatch and ``RAGBITS_TENANT_ID`` name."""

    scopes: Mapping[str, Scope] = field(default_factory=dict)
    role_scopes: Mapping[str, frozenset[str]] = field(default_factory=dict)
    role_names: tuple[str, ...] = ()
    tenants: tuple[str, ...] = ()

    @staticmethod
    def build(
        scopes: Iterable[tuple[str, str] | Scope | str] = (),
        roles: Mapping[str, Iterable[str]] | None = None,
        role_names: Iterable[str] = (),
        tenants: Iterable[str] = (),
    ) -> Declarations:
        """Validate and normalise what ``permissions(...)`` was given. Raises :class:`PermissionsError`
        on a malformed id, a duplicate, a role mapping naming an undeclared scope or a blank
        tenant — at registration, where the application author is, rather than at the first
        request."""
        declared: dict[str, Scope] = {ADMIN_SCOPE: Scope(ADMIN_SCOPE, "Administer scopes and permissions", True)}
        for entry in scopes:
            if isinstance(entry, Scope):
                scope_id, description = entry.id, entry.description
            elif isinstance(entry, str):
                scope_id, description = entry, ""
            elif isinstance(entry, tuple) and len(entry) == 2:
                scope_id, description = entry
            else:
                raise PermissionsError(f"a declared scope is an id, an (id, description) pair or a Scope: {entry!r}")
            validate_scope_id(scope_id)
            validate_description(description)
            if scope_id in declared and scope_id != ADMIN_SCOPE:
                raise PermissionsError(f"scope {scope_id!r} is declared twice")
            declared[scope_id] = Scope(scope_id, description, True)

        mappings: dict[str, frozenset[str]] = {ADMIN_ROLE: frozenset({ADMIN_SCOPE})}
        for role, role_scope_ids in (roles or {}).items():
            validate_role(role)
            ids = frozenset(role_scope_ids)
            unknown = sorted(ids - set(declared))
            if unknown:
                raise PermissionsError(f"role {role!r} maps to undeclared scope(s) {unknown}")
            mappings[role] = ids

        names: list[str] = []
        for name in (*mappings, *role_names):
            validate_role(name)
            if name not in names:
                names.append(name)

        known_tenants: list[str] = []
        for tenant in tenants:
            validate_tenant(tenant)
            if tenant not in known_tenants:
                known_tenants.append(tenant)
        return Declarations(
            scopes=declared, role_scopes=mappings, role_names=tuple(names), tenants=tuple(known_tenants)
        )

    def console_tenants(self) -> tuple[str, ...]:
        """The tenants the launcher console may administer, the default first — the declared
        ones, or the deployment's default tenant when the application declared none."""
        if self.tenants:
            return self.tenants
        from rb2.ext.config import default_tenant

        return (default_tenant(),)


def validate_scope_id(scope_id: Any) -> str:
    if not isinstance(scope_id, str) or not SCOPE_ID_RE.fullmatch(scope_id) or len(scope_id) > SCOPE_ID_MAX_CHARS:
        raise PermissionsError(
            f"scope id {scope_id!r} must match {SCOPE_ID_RE.pattern} and be at most {SCOPE_ID_MAX_CHARS} characters"
        )
    return scope_id


def validate_description(description: Any) -> str:
    if not isinstance(description, str) or len(description) > SCOPE_DESCRIPTION_MAX_CHARS:
        raise PermissionsError(f"a scope description must be a string of at most {SCOPE_DESCRIPTION_MAX_CHARS} chars")
    return description


def validate_role(role: Any) -> str:
    if not isinstance(role, str) or not role.strip() or role != role.strip() or len(role) > ROLE_MAX_CHARS:
        raise PermissionsError(f"role {role!r} must be a non-blank name of at most {ROLE_MAX_CHARS} characters")
    return role


def validate_tenant(tenant: Any) -> str:
    if not isinstance(tenant, str) or not tenant.strip() or tenant != tenant.strip() or len(tenant) > TENANT_MAX_CHARS:
        raise PermissionsError(f"tenant {tenant!r} must be a non-blank id of at most {TENANT_MAX_CHARS} characters")
    return tenant


def validate_user_id(user_id: Any) -> str:
    if not isinstance(user_id, str) or not user_id or len(user_id) > USER_ID_MAX_CHARS:
        raise PermissionsError("a user assignment needs a non-empty user id")
    return user_id


# --- the rule -----------------------------------------------------------------------------------


def combine(
    catalog: Collection[str],
    role_scopes: Mapping[str, Collection[str]],
    roles: Iterable[str],
    grants: Collection[str] = (),
    denies: Collection[str] = (),
) -> frozenset[str]:
    """The scopes a principal holds, given everything that could confer or withhold one.

    Union of what every carried role maps to and what was granted directly, minus every direct
    deny, intersected with the catalog. Pure and order-free: the same inputs give the same answer
    whichever caller asks, which is the whole point of having exactly one of these.
    """
    held: set[str] = set()
    for role in roles:
        held.update(role_scopes.get(role, ()))
    held.update(grants)
    held.difference_update(denies)
    return frozenset(held & set(catalog))


# --- reads ----------------------------------------------------------------------------------------


def _string_list(row: dict | None, key: str) -> list[str]:
    values = row.get(key) if row else None
    return [v for v in values if isinstance(v, str)] if isinstance(values, list) else []


def catalog_in(view: ReadView, declared: Declarations, tenant_id: str) -> dict[str, Scope]:
    """Every scope this tenant may hold: the declared ones, then the tenant's own rows, by id."""
    scopes = dict(declared.scopes)
    for (_, scope_id), row in view.prefix(SCOPES, tenant_id):
        if scope_id not in scopes:
            scopes[scope_id] = Scope(scope_id, str(row.get("description") or ""), False)
    return dict(sorted(scopes.items()))


def role_scopes_in(view: ReadView, declared: Declarations, tenant_id: str) -> dict[str, frozenset[str]]:
    """Every role mapping in force: the declared defaults, each replaced by a stored row when the
    tenant has one, plus every role the tenant mapped that code never declared."""
    mappings = dict(declared.role_scopes)
    for (_, role), row in view.prefix(ROLE_SCOPES, tenant_id):
        mappings[role] = frozenset(_string_list(row, "scopes"))
    return dict(sorted(mappings.items()))


def stored_roles_in(view: ReadView, tenant_id: str) -> set[str]:
    return {role for (_, role), _ in view.prefix(ROLE_SCOPES, tenant_id)}


def known_roles_in(view: ReadView, declared: Declarations, tenant_id: str) -> frozenset[str]:
    """Every role name this tenant knows: the declared ones (``admin`` among them, and whatever
    ``permissions(role_names=...)`` listed) and every role the tenant mapped — the console's role
    picker's list, as one set."""
    return frozenset(declared.role_names) | frozenset(role_scopes_in(view, declared, tenant_id))


def user_scopes_in(view: ReadView, tenant_id: str, user_id: str) -> tuple[frozenset[str], frozenset[str]]:
    """``(grants, denies)`` for one user — both empty when nothing was ever assigned."""
    row = view.get(USER_SCOPES, (tenant_id, user_id))
    return frozenset(_string_list(row, "grants")), frozenset(_string_list(row, "denies"))


def all_user_scopes_in(view: ReadView, tenant_id: str) -> list[tuple[str, frozenset[str], frozenset[str]]]:
    return [
        (user_id, frozenset(_string_list(row, "grants")), frozenset(_string_list(row, "denies")))
        for (_, user_id), row in view.prefix(USER_SCOPES, tenant_id)
    ]


def account_access_in(view: ReadView, tenant_id: str, user_id: str) -> AccountAccess:
    """What is recorded for one account, ``provisioned`` false when nothing is."""
    row = view.get(ACCOUNT_ACCESS, (tenant_id, user_id))
    if row is None:
        return AccountAccess()
    expires_at = row.get("expires_at")
    return AccountAccess(
        roles=tuple(_string_list(row, "roles")),
        disabled=bool(row.get("disabled")),
        provisioned=True,
        expires_at=str(expires_at) if expires_at is not None else None,
        source=str(row["source"]) if row.get("source") else None,
    )


def all_account_access_in(view: ReadView, tenant_id: str) -> dict[str, AccountAccess]:
    """Every recorded account of one tenant, by user id."""
    return {
        user_id: account_access_in(view, tenant_id, user_id)
        for (_, user_id), _ in view.prefix(ACCOUNT_ACCESS, tenant_id)
    }


def effective_roles_in(view: ReadView, principal: Principal) -> tuple[frozenset[str], bool]:
    """``(roles in force, admitted)`` for a principal: the recorded ones when a row exists, and
    whether that row still stands. A service account's are its identity contributor's (ADR 0220)."""
    if principal.is_service_account or not principal.user_id:
        return frozenset(principal.roles), True
    access = account_access_in(view, principal.tenant_key, principal.user_id)
    if not access.provisioned:
        return frozenset(principal.roles), True
    return frozenset(access.roles), access.active()


def effective_scopes_in(view: ReadView, declared: Declarations, principal: Principal) -> frozenset[str]:
    """What ``principal`` holds right now, read from one snapshot.

    The **anonymous** principal — the no-auth escape hatch's synthetic caller — holds every scope in
    the catalog. That is what the hatch means everywhere else in ragbits (ownership checks relax for
    it, the launcher's console is open), and it is what the reference application did under
    ``AUTH=disabled``; a gate that locked a developer out of their own admin panel would only be
    worked around. The hatch refuses to construct on a reachable origin, so this never faces a
    browser that is not on localhost.
    """
    catalog = catalog_in(view, declared, principal.tenant_key)
    if principal.anonymous:
        return frozenset(catalog)
    # A disabled or expired account holds nothing, even on a path that took no identity step — a
    # gate must not depend on who resolved the principal it was handed.
    roles, admitted = effective_roles_in(view, principal)
    if not admitted:
        return frozenset()
    grants, denies = user_scopes_in(view, principal.tenant_key, principal.user_id) if principal.user_id else ((), ())
    return combine(catalog, role_scopes_in(view, declared, principal.tenant_key), roles, grants, denies)


# --- writes -----------------------------------------------------------------------------------------


def _check_known(catalog: Mapping[str, Scope], scope_ids: Iterable[str]) -> list[str]:
    ids = sorted(set(scope_ids))
    for scope_id in ids:
        validate_scope_id(scope_id)
    unknown = [scope_id for scope_id in ids if scope_id not in catalog]
    if unknown:
        raise PermissionsError(f"unknown scope(s) {unknown}")
    return ids


def _guard_lockout(txn: WriteView, declared: Declarations, actor: Principal | None) -> None:
    """Refuse the transaction if the caller no longer holds the admin scope after it. Runs inside
    the write, so the refusal is a rollback and nothing half-applied survives."""
    if actor is not None and ADMIN_SCOPE not in effective_scopes_in(txn, declared, actor):
        raise LockoutError("this change would remove your own permissions:admin scope")


def add_scope(txn: WriteView, declared: Declarations, tenant_id: str, scope_id: str, description: str) -> Scope:
    validate_scope_id(scope_id)
    validate_description(description)
    if scope_id in catalog_in(txn, declared, tenant_id):
        raise PermissionsError(f"scope {scope_id!r} already exists")
    txn.put(SCOPES, (tenant_id, scope_id), {"description": description, "created_at": now_utc()})
    return Scope(scope_id, description, False)


def remove_scope(txn: WriteView, declared: Declarations, tenant_id: str, scope_id: str) -> bool:
    """Delete a custom scope and every reference to it — the role mappings and the user
    assignments that named it are rewritten in the same transaction, so nothing dangles.
    ``False`` when there was no such custom scope. A **declared** scope is refused: it is code's,
    and deleting its row would change nothing."""
    if scope_id in declared.scopes:
        raise PermissionsError(f"scope {scope_id!r} is declared by the application and cannot be deleted here")
    if not txn.delete(SCOPES, (tenant_id, scope_id)):
        return False
    stamp = now_utc()
    for (_, role), row in txn.prefix(ROLE_SCOPES, tenant_id):
        scopes = _string_list(row, "scopes")
        if scope_id in scopes:
            kept = [s for s in scopes if s != scope_id]
            txn.put(ROLE_SCOPES, (tenant_id, role), {"scopes": kept, "updated_at": stamp})
    for (_, user_id), row in txn.prefix(USER_SCOPES, tenant_id):
        grants, denies = _string_list(row, "grants"), _string_list(row, "denies")
        if scope_id in grants or scope_id in denies:
            kept_grants = [s for s in grants if s != scope_id]
            kept_denies = [s for s in denies if s != scope_id]
            _put_user(txn, tenant_id, user_id, kept_grants, kept_denies)
    return True


def set_role_scopes(
    txn: WriteView,
    declared: Declarations,
    tenant_id: str,
    role: str,
    scope_ids: Iterable[str],
    *,
    actor: Principal | None = None,
) -> list[str]:
    """Replace what ``role`` confers. Every id must be in the catalog (422 at the boundary rather
    than a stored string nothing can ever satisfy)."""
    validate_role(role)
    ids = _check_known(catalog_in(txn, declared, tenant_id), scope_ids)
    txn.put(ROLE_SCOPES, (tenant_id, role), {"scopes": ids, "updated_at": now_utc()})
    _guard_lockout(txn, declared, actor)
    return ids


def clear_role_scopes(
    txn: WriteView, declared: Declarations, tenant_id: str, role: str, *, actor: Principal | None = None
) -> bool:
    """Drop the stored mapping, which puts the declared default (if any) back in force."""
    deleted = txn.delete(ROLE_SCOPES, (tenant_id, role))
    _guard_lockout(txn, declared, actor)
    return deleted


def _put_user(txn: WriteView, tenant_id: str, user_id: str, grants: list[str], denies: list[str]) -> None:
    if not grants and not denies:
        txn.delete(USER_SCOPES, (tenant_id, user_id))
    else:
        txn.put(USER_SCOPES, (tenant_id, user_id), {"grants": grants, "denies": denies, "updated_at": now_utc()})


def set_user_scopes(
    txn: WriteView,
    declared: Declarations,
    tenant_id: str,
    user_id: str,
    grants: Iterable[str],
    denies: Iterable[str],
    *,
    actor: Principal | None = None,
) -> tuple[list[str], list[str]]:
    """Replace one user's direct grants and denies. A scope in both lists is refused rather than
    resolved: the rule says the deny would win, but an administrator who wrote both almost
    certainly meant one of them. Both empty deletes the row — "no assignment" has one spelling."""
    validate_user_id(user_id)
    catalog = catalog_in(txn, declared, tenant_id)
    grant_ids, deny_ids = _check_known(catalog, grants), _check_known(catalog, denies)
    if overlap := sorted(set(grant_ids) & set(deny_ids)):
        raise PermissionsError(f"scope(s) {overlap} cannot be both granted and denied")
    _put_user(txn, tenant_id, user_id, grant_ids, deny_ids)
    _guard_lockout(txn, declared, actor)
    return grant_ids, deny_ids


def update_user_scopes(
    txn: WriteView,
    declared: Declarations,
    tenant_id: str,
    user_id: str,
    *,
    grants: Iterable[str] | None = None,
    denies: Iterable[str] | None = None,
    actor: Principal | None = None,
) -> tuple[list[str], list[str]]:
    """Replace one user's direct grants, denies, or both, keeping a half left ``None`` exactly as it
    is stored — read and written in the one transaction, so an edit to the grants can never drop a
    deny someone recorded meanwhile. The same refusals as :func:`set_user_scopes`."""
    stored_grants, stored_denies = user_scopes_in(txn, tenant_id, user_id)
    return set_user_scopes(
        txn,
        declared,
        tenant_id,
        user_id,
        stored_grants if grants is None else grants,
        stored_denies if denies is None else denies,
        actor=actor,
    )


def _validated_roles(roles: Iterable[str]) -> list[str]:
    names = sorted(set(roles))
    if len(names) > MAX_ACCOUNT_ROLES:
        raise PermissionsError(f"an account holds at most {MAX_ACCOUNT_ROLES} roles")
    for role in names:
        validate_role(role)
    return names


def provision_account(txn: WriteView, tenant_id: str, user_id: str, roles: Iterable[str], source: str) -> AccountAccess:
    """Record an account that has no record, or answer the one it has untouched. Create-only: this
    is an application's first statement about an account, and an operator's decision outranks it."""
    validate_user_id(user_id)
    if not isinstance(source, str) or not source or source == CONSOLE_SOURCE:
        raise PermissionsError("provisioning names its own source")
    existing = account_access_in(txn, tenant_id, user_id)
    if existing.provisioned:
        return existing
    stamp = now_utc()
    txn.put(
        ACCOUNT_ACCESS,
        (tenant_id, user_id),
        {
            "roles": _validated_roles(roles),
            "disabled": False,
            "expires_at": None,
            "source": source,
            "created_at": stamp,
            "updated_at": stamp,
            "updated_by": source,
        },
    )
    return account_access_in(txn, tenant_id, user_id)


#: Sentinel for "leave it": ``None`` is a meaningful ``expires_at`` (it stands until removed).
KEEP: Any = object()


def set_account_access(
    txn: WriteView,
    declared: Declarations,
    tenant_id: str,
    user_id: str,
    *,
    roles: Iterable[str] | None = None,
    disabled: bool | None = None,
    expires_at: str | None = KEEP,
    by: str = CONSOLE_SOURCE,
    fallback_roles: Iterable[str] = (),
    offered_roles: Iterable[str] = (),
) -> AccountAccess:
    """An operator's write: the halves given replace, the rest stay, in one transaction. The first
    write to an account starts from ``fallback_roles`` — what it holds today — so disabling someone
    never also strips their roles. A role must be one this tenant knows, unless the account already
    holds it: a role retired from code must not make its holder's row unsaveable."""
    validate_user_id(user_id)
    stored = account_access_in(txn, tenant_id, user_id)
    held = set(stored.roles) if stored.provisioned else set(fallback_roles)
    names = _validated_roles(held if roles is None else roles)
    unknown = sorted(set(names) - held - set(offered_roles) - known_roles_in(txn, declared, tenant_id))
    if unknown:
        raise PermissionsError(f"unknown role(s) {unknown}")
    if expires_at is not KEEP and expires_at is not None:
        try:
            datetime.fromisoformat(expires_at)
        except (TypeError, ValueError) as exc:
            raise PermissionsError(f"{expires_at!r} is not a timestamp") from exc
    stamp = now_utc()
    row = txn.get(ACCOUNT_ACCESS, (tenant_id, user_id)) or {"created_at": stamp}
    txn.put(
        ACCOUNT_ACCESS,
        (tenant_id, user_id),
        {
            **row,
            "roles": names,
            "disabled": stored.disabled if disabled is None else disabled,
            "expires_at": stored.expires_at if expires_at is KEEP else expires_at,
            "source": CONSOLE_SOURCE,
            "updated_at": stamp,
            "updated_by": by,
        },
    )
    return account_access_in(txn, tenant_id, user_id)


def forget_account(txn: WriteView, tenant_id: str, user_id: str) -> bool:
    """Drop what is recorded about a removed account: its access, grants and denies."""
    had_access = txn.delete(ACCOUNT_ACCESS, (tenant_id, user_id))
    had_scopes = txn.delete(USER_SCOPES, (tenant_id, user_id))
    return bool(had_access or had_scopes)


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every permissions row of one tenant."""
    return {
        "scopes": view.delete_prefix(SCOPES, tenant_id),
        "role_scopes": view.delete_prefix(ROLE_SCOPES, tenant_id),
        "user_scopes": view.delete_prefix(USER_SCOPES, tenant_id),
        "account_access": view.delete_prefix(ACCOUNT_ACCESS, tenant_id),
    }


class PermissionStore:
    """Takes the app's :class:`rb2.db.Database` and the application's :class:`Declarations`;
    the ``a*`` methods are the async surface the routes, the turn hook and the evaluator use.
    Every write names its tenant (ADR 0033) and none names a conversation."""

    def __init__(self, db: Database, declared: Declarations) -> None:
        self.db = db
        self.declared = declared

    async def acatalog(self, tenant_id: str) -> dict[str, Scope]:
        return await self.db.aread(lambda view: catalog_in(view, self.declared, tenant_id))

    async def arole_scopes(self, tenant_id: str) -> dict[str, frozenset[str]]:
        return await self.db.aread(lambda view: role_scopes_in(view, self.declared, tenant_id))

    async def astored_roles(self, tenant_id: str) -> set[str]:
        return await self.db.aread(lambda view: stored_roles_in(view, tenant_id))

    async def aknown_roles(self, tenant_id: str) -> frozenset[str]:
        return await self.db.aread(lambda view: known_roles_in(view, self.declared, tenant_id))

    async def auser_scopes(self, tenant_id: str, user_id: str) -> tuple[frozenset[str], frozenset[str]]:
        return await self.db.aread(lambda view: user_scopes_in(view, tenant_id, user_id))

    async def aall_user_scopes(self, tenant_id: str) -> list[tuple[str, frozenset[str], frozenset[str]]]:
        return await self.db.aread(lambda view: all_user_scopes_in(view, tenant_id))

    async def aaccount_access(self, tenant_id: str, user_id: str) -> AccountAccess:
        return await self.db.aread(lambda view: account_access_in(view, tenant_id, user_id))

    async def aall_account_access(self, tenant_id: str) -> dict[str, AccountAccess]:
        return await self.db.aread(lambda view: all_account_access_in(view, tenant_id))

    async def aprovision_account(
        self, tenant_id: str, user_id: str, roles: Iterable[str], source: str
    ) -> AccountAccess:
        names = list(roles)
        return await self._write(tenant_id, lambda txn: provision_account(txn, tenant_id, user_id, names, source))

    async def aset_account_access(
        self,
        tenant_id: str,
        user_id: str,
        *,
        roles: Iterable[str] | None = None,
        disabled: bool | None = None,
        expires_at: str | None = KEEP,
        by: str = CONSOLE_SOURCE,
        fallback_roles: Iterable[str] = (),
        offered_roles: Iterable[str] = (),
    ) -> AccountAccess:
        names = list(roles) if roles is not None else None
        fallback, offered = list(fallback_roles), list(offered_roles)
        return await self._write(
            tenant_id,
            lambda txn: set_account_access(
                txn,
                self.declared,
                tenant_id,
                user_id,
                roles=names,
                disabled=disabled,
                expires_at=expires_at,
                by=by,
                fallback_roles=fallback,
                offered_roles=offered,
            ),
        )

    async def aforget_account(self, tenant_id: str, user_id: str) -> bool:
        return await self._write(tenant_id, lambda txn: forget_account(txn, tenant_id, user_id))

    async def aeffective_scopes(self, principal: Principal) -> frozenset[str]:
        return await self.db.aread(lambda view: effective_scopes_in(view, self.declared, principal))

    async def aadd_scope(self, tenant_id: str, scope_id: str, description: str) -> Scope:
        return await self._write(tenant_id, lambda txn: add_scope(txn, self.declared, tenant_id, scope_id, description))

    async def aremove_scope(self, tenant_id: str, scope_id: str) -> bool:
        return await self._write(tenant_id, lambda txn: remove_scope(txn, self.declared, tenant_id, scope_id))

    async def aset_role_scopes(
        self, tenant_id: str, role: str, scope_ids: Iterable[str], *, actor: Principal | None = None
    ) -> list[str]:
        ids = list(scope_ids)
        return await self._write(
            tenant_id, lambda txn: set_role_scopes(txn, self.declared, tenant_id, role, ids, actor=actor)
        )

    async def aclear_role_scopes(self, tenant_id: str, role: str, *, actor: Principal | None = None) -> bool:
        return await self._write(
            tenant_id, lambda txn: clear_role_scopes(txn, self.declared, tenant_id, role, actor=actor)
        )

    async def aupdate_user_scopes(
        self,
        tenant_id: str,
        user_id: str,
        *,
        grants: Iterable[str] | None = None,
        denies: Iterable[str] | None = None,
        actor: Principal | None = None,
    ) -> tuple[list[str], list[str]]:
        grant_ids = list(grants) if grants is not None else None
        deny_ids = list(denies) if denies is not None else None
        return await self._write(
            tenant_id,
            lambda txn: update_user_scopes(
                txn, self.declared, tenant_id, user_id, grants=grant_ids, denies=deny_ids, actor=actor
            ),
        )

    async def aset_user_scopes(
        self,
        tenant_id: str,
        user_id: str,
        grants: Iterable[str],
        denies: Iterable[str],
        *,
        actor: Principal | None = None,
    ) -> tuple[list[str], list[str]]:
        grant_ids, deny_ids = list(grants), list(denies)
        return await self._write(
            tenant_id,
            lambda txn: set_user_scopes(txn, self.declared, tenant_id, user_id, grant_ids, deny_ids, actor=actor),
        )

    async def _write(self, tenant_id: str, fn):  # type: ignore[no-untyped-def]
        return await self.db.awrite(fn, PERMISSIONS_MODULE.module_id, replicate=Context(tenant_id))
