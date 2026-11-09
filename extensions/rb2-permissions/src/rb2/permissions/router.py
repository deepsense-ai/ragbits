"""The ``/api/permissions`` routes: the caller's own scopes, and the administration of the catalog,
the role mappings and the user assignments — and the ``/api/console/permissions`` routes, the same
administration reached by the launcher console (ADR 0107).

Every ``/api/permissions`` route resolves its tenant from the caller's :class:`Principal` and
**never** from the payload: an administrator administers the tenant they are signed into, and
there is nothing a client can send to reach another. The administration routes are themselves
gated on a scope — :data:`~rb2.permissions.store.ADMIN_SCOPE`, through the same
:func:`require_scope` any application route would use — so the feature has no privileged path of
its own.

The ``/api/console/permissions`` routes are launcher-only (:func:`rb2.serve.launcher.launcher_only`):
they answer a token the launcher signed for this instance with the ``permissions-read`` or
``permissions-manage`` scope, and nothing else — not a session, not a bearer. A launcher call
carries no principal and so no tenant; it names one in ``?tenant=``, checked against the tenants
the application declared (``permissions(tenants=...)``), and administers that one. The console
never reaches these routes directly: the launcher gates them on its own ``project_scopes.read`` /
``project_scopes.manage`` permissions and relays. Both routers run the same bodies, so what the
console shows is what a signed-in administrator would see.

Identifiers of the operated-on record travel in the query string or the JSON body, never a path
segment (ADR 0054): a scope id, a role name and a user id are all externally supplied strings.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import database, get_principal, launcher_only
from rb2.ext.identity import (
    PERSON,
    SERVICE_ACCOUNT,
    AccountAccess,
    AccountRecord,
    ServiceAccounts,
    account_inventory,
    linked_identities,
)

from .evaluate import PermissionEvaluator, explain_in, permissions_of_request, require_scope
from .store import (
    ADMIN_SCOPE,
    KEEP,
    ROLE_MAX_CHARS,
    SCOPE_DESCRIPTION_MAX_CHARS,
    SCOPE_ID_MAX_CHARS,
    TENANT_MAX_CHARS,
    USER_ID_MAX_CHARS,
    LockoutError,
    PermissionsError,
    Scope,
)

router = APIRouter(prefix="/api/permissions", tags=["permissions"])

#: The launcher console's face of the same administration. Under ``/api/console`` beside the other
#: relayed surfaces (the agent-image contract's launcher-only routes), not under ``/api/permissions``,
#: because the gate is a different kind of thing: a signed launcher token rather than a principal.
console_router = APIRouter(prefix="/api/console/permissions", tags=["permissions"])

#: The token scopes the launcher mints for these routes (`launcher/ragbits/src/identity.rs`).
CONSOLE_SCOPE_READ = "permissions-read"
CONSOLE_SCOPE_MANAGE = "permissions-manage"

_admin = require_scope(ADMIN_SCOPE)
_console_read = launcher_only(CONSOLE_SCOPE_READ)
_console_manage = launcher_only(CONSOLE_SCOPE_MANAGE)


# --- wire shapes ----------------------------------------------------------------------------------


class ScopeOut(BaseModel):
    id: str
    description: str
    declared: bool


class NewScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=SCOPE_ID_MAX_CHARS)
    description: str = Field(default="", max_length=SCOPE_DESCRIPTION_MAX_CHARS)


class RoleMappingOut(BaseModel):
    role: str
    scopes: list[str]
    #: Code declares a default for this role (``permissions(roles=...)`` or the admin role).
    declared: bool
    #: A stored row replaces the declared default; deleting it restores the default.
    stored: bool


class RoleMappingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str = Field(min_length=1, max_length=ROLE_MAX_CHARS)
    scopes: list[str] = Field(default_factory=list, max_length=256)


class UserAssignmentOut(BaseModel):
    user_id: str
    grants: list[str]
    denies: list[str]


class UserAssignmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=USER_ID_MAX_CHARS)
    grants: list[str] = Field(default_factory=list, max_length=256)
    denies: list[str] = Field(default_factory=list, max_length=256)


class AccountAccessIn(BaseModel):
    """One account's edit. A field left out stays as it is; ``expires_at: null`` clears the expiry."""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=USER_ID_MAX_CHARS)
    roles: list[str] | None = Field(default=None, max_length=32)
    disabled: bool | None = None
    expires_at: str | None = None
    #: Who is acting, as the launcher authenticated them. Launcher-signed, so it can say.
    by: str = Field(default="console", min_length=1, max_length=320)
    #: The launcher vouches that a sign-in linked this person, for an identity contributor that
    #: keeps no row for them: an application signing people straight in from the assertion.
    linked: bool = False
    #: Roles the identity contributor offers beside the catalog's, from the same console list.
    offered_roles: list[str] = Field(default_factory=list, max_length=256)


def _scope_out(scope: Scope) -> ScopeOut:
    return ScopeOut(id=scope.id, description=scope.description, declared=scope.declared)


def _refused(exc: PermissionsError) -> HTTPException:
    """A store refusal as the status it deserves: a lock-out is a conflict with the caller's own
    standing (409), everything else is a payload the catalog does not accept (422)."""
    if isinstance(exc, LockoutError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


# --- the caller's own standing -----------------------------------------------------------------------


@router.get("/me")
async def api_my_permissions(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """What *this* caller holds — the roles the identity seam resolved and the scopes they come to.
    Any signed-in caller may ask; it is what the panel reads to decide whether to offer itself, and
    what an application UI reads to hide an affordance the server would refuse anyway."""
    scopes = await permissions_of_request(request).scopes_for(principal)
    return {"scopes": sorted(scopes), "roles": sorted(principal.roles), "admin": ADMIN_SCOPE in scopes}


# --- the catalog ---------------------------------------------------------------------------------------


async def _list_scopes(evaluator: PermissionEvaluator, tenant: str) -> dict:
    catalog = await evaluator.store.acatalog(tenant)
    return {"scopes": [_scope_out(scope).model_dump() for scope in catalog.values()]}


async def _list_role_mappings(evaluator: PermissionEvaluator, tenant: str) -> dict:
    """Every mapping in force, plus the role names the console should offer: the declared ones,
    the mapped ones, and whatever the application listed in ``permissions(role_names=...)``."""
    mappings = await evaluator.store.arole_scopes(tenant)
    stored = await evaluator.store.astored_roles(tenant)
    declared = evaluator.declared
    roles = [
        RoleMappingOut(
            role=role, scopes=sorted(scopes), declared=role in declared.role_scopes, stored=role in stored
        ).model_dump()
        for role, scopes in mappings.items()
    ]
    known = list(declared.role_names)
    for role in sorted(mappings):
        if role not in known:
            known.append(role)
    return {"roles": roles, "known_roles": known}


async def _set_role_mapping(
    evaluator: PermissionEvaluator, tenant: str, body: RoleMappingIn, actor: Principal | None
) -> dict:
    """Replace what a role confers. Refused (422) for an unknown scope; refused (409) when the
    change would strip the acting principal of the admin scope."""
    store = evaluator.store
    try:
        scopes = await store.aset_role_scopes(tenant, body.role, body.scopes, actor=actor)
    except PermissionsError as exc:
        raise _refused(exc) from exc
    return RoleMappingOut(
        role=body.role, scopes=scopes, declared=body.role in store.declared.role_scopes, stored=True
    ).model_dump()


async def _clear_role_mapping(
    evaluator: PermissionEvaluator, tenant: str, role: str, actor: Principal | None
) -> Response:
    """Drop the stored mapping, restoring the declared default if the role has one. A role with
    no stored row answers 404 — there was nothing to clear."""
    try:
        cleared = await evaluator.store.aclear_role_scopes(tenant, role, actor=actor)
    except PermissionsError as exc:
        raise _refused(exc) from exc
    if not cleared:
        raise HTTPException(status_code=404, detail="no stored mapping for that role")
    return Response(status_code=204)


async def _list_user_assignments(evaluator: PermissionEvaluator, tenant: str, user_id: str | None) -> dict:
    """Every user with a direct assignment in this tenant; with ``user_id``, that one user's
    (empty lists when they have none — never a 404, "nothing assigned" is a normal state)."""
    store = evaluator.store
    if user_id is not None:
        grants, denies = await store.auser_scopes(tenant, user_id)
        one = UserAssignmentOut(user_id=user_id, grants=sorted(grants), denies=sorted(denies))
        return {"users": [one.model_dump()]}
    rows = await store.aall_user_scopes(tenant)
    return {
        "users": [
            UserAssignmentOut(user_id=uid, grants=sorted(grants), denies=sorted(denies)).model_dump()
            for uid, grants, denies in rows
        ]
    }


async def _set_user_assignment(
    evaluator: PermissionEvaluator, tenant: str, body: UserAssignmentIn, actor: Principal | None
) -> dict:
    """Replace one user's direct grants and denies. Both empty removes the assignment."""
    try:
        grants, denies = await evaluator.store.aset_user_scopes(
            tenant, body.user_id, body.grants, body.denies, actor=actor
        )
    except PermissionsError as exc:
        raise _refused(exc) from exc
    return UserAssignmentOut(user_id=body.user_id, grants=grants, denies=denies).model_dump()


@router.get("/scopes")
async def api_list_scopes(request: Request, principal: Principal = Depends(_admin)) -> dict:
    return await _list_scopes(permissions_of_request(request), principal.tenant_key)


@router.post("/scopes", status_code=201)
async def api_add_scope(body: NewScope, request: Request, principal: Principal = Depends(_admin)) -> dict:
    """Add a custom scope to this tenant's catalog. 409 when the id is taken — by a row or by a
    declared scope, which the panel shows alike."""
    store = permissions_of_request(request).store
    try:
        scope = await store.aadd_scope(principal.tenant_key, body.id, body.description)
    except PermissionsError as exc:
        if "already exists" in str(exc):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise _refused(exc) from exc
    return _scope_out(scope).model_dump()


@router.delete("/scopes", status_code=204, response_class=Response)
async def api_remove_scope(
    request: Request,
    scope_id: str = Query(min_length=1, max_length=SCOPE_ID_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> Response:
    """Delete a custom scope and every mapping or assignment that named it, in one transaction.
    A declared scope is code's and answers 409; an id nobody knows answers 404."""
    store = permissions_of_request(request).store
    try:
        removed = await store.aremove_scope(principal.tenant_key, scope_id)
    except PermissionsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="unknown scope")
    return Response(status_code=204)


# --- role mappings ----------------------------------------------------------------------------------------


@router.get("/roles")
async def api_list_role_mappings(request: Request, principal: Principal = Depends(_admin)) -> dict:
    return await _list_role_mappings(permissions_of_request(request), principal.tenant_key)


@router.put("/roles")
async def api_set_role_mapping(body: RoleMappingIn, request: Request, principal: Principal = Depends(_admin)) -> dict:
    return await _set_role_mapping(permissions_of_request(request), principal.tenant_key, body, principal)


@router.delete("/roles", status_code=204, response_class=Response)
async def api_clear_role_mapping(
    request: Request,
    role: str = Query(min_length=1, max_length=ROLE_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> Response:
    return await _clear_role_mapping(permissions_of_request(request), principal.tenant_key, role, principal)


# --- user assignments ---------------------------------------------------------------------------------------


@router.get("/users")
async def api_list_user_assignments(
    request: Request,
    user_id: str | None = Query(default=None, min_length=1, max_length=USER_ID_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> dict:
    return await _list_user_assignments(permissions_of_request(request), principal.tenant_key, user_id)


@router.put("/users")
async def api_set_user_assignment(
    body: UserAssignmentIn, request: Request, principal: Principal = Depends(_admin)
) -> dict:
    return await _set_user_assignment(permissions_of_request(request), principal.tenant_key, body, principal)


# --- the launcher console's face -------------------------------------------------------------------------
#
# No actor is passed to the writes: the lock-out guard protects the *caller's own* admin scope, and
# a console operator holds no project principal to protect. A launcher operator can therefore take
# `permissions:admin` from every project role — deliberately, since the launcher is where it can be
# put back, and a console that could not undo a chat-side mistake would be the weaker of the two.


def _console_tenant(request: Request, tenant: str | None) -> str:
    """Which tenant a launcher call administers: the one it named, or the application's default.

    Only a declared tenant (or the deployment default when none is declared) is accepted. The
    launcher is trusted, but a typo would otherwise write rows for a tenant nobody signs in under,
    and the console would show them as if they applied to someone."""
    known = permissions_of_request(request).declared.console_tenants()
    if tenant is None:
        return known[0]
    if tenant not in known:
        raise HTTPException(status_code=422, detail=f"unknown tenant {tenant!r}; declared: {list(known)}")
    return tenant


_TENANT_QUERY: Any = Query(default=None, min_length=1, max_length=TENANT_MAX_CHARS)

#: The same backstop the directory listing has: not a page size, and the answer says when it bites.
ACCOUNT_LIMIT = 5_000


def _account_out(
    record: AccountRecord,
    access: AccountAccess,
    grants: Iterable[str] = (),
    denies: Iterable[str] = (),
) -> dict:
    """One account as the console's Users and Service accounts lists read it (ADR 0222, ADR 0223)."""
    recorded = access.provisioned and record.kind == PERSON
    return {
        "user_id": record.user_id,
        "tenant_key": record.tenant_key,
        "kind": record.kind,
        "name": record.name,
        "email": record.email,
        "email_verified": record.email_verified,
        "origin": record.origin,
        "origin_source": record.origin_source,
        "created_at": record.created_at,
        "pending": record.pending,
        "roles": sorted(access.roles if recorded else record.roles),
        "disabled": access.disabled if recorded else record.disabled,
        "expires_at": access.expires_at if recorded else None,
        "access_source": access.source if recorded else None,
        "provisioned": recorded,
        "grants": sorted(grants),
        "denies": sorted(denies),
    }


async def _inventory(request: Request, tenant: str) -> list[AccountRecord] | None:
    inventory = account_inventory(request.app)
    return None if inventory is None else list(await inventory.accounts(tenant))


async def _record(request: Request, tenant: str, user_id: str) -> AccountRecord | None:
    return next((row for row in await _inventory(request, tenant) or () if row.user_id == user_id), None)


@console_router.get("/tenants", dependencies=[Depends(_console_read)])
async def console_tenants(request: Request) -> dict:
    """The tenants the console may administer, the default first — what its picker offers."""
    known = permissions_of_request(request).declared.console_tenants()
    return {"tenants": list(known), "default": known[0]}


@console_router.get("/scopes", dependencies=[Depends(_console_read)])
async def console_list_scopes(request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    """The catalog as the console shows it — read-only there: a declared scope is the
    application's code, and a custom one is added from the chat side's own routes, if at all."""
    return await _list_scopes(permissions_of_request(request), _console_tenant(request, tenant))


@console_router.get("/roles", dependencies=[Depends(_console_read)])
async def console_list_role_mappings(request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    return await _list_role_mappings(permissions_of_request(request), _console_tenant(request, tenant))


@console_router.put("/roles", dependencies=[Depends(_console_manage)])
async def console_set_role_mapping(body: RoleMappingIn, request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    return await _set_role_mapping(permissions_of_request(request), _console_tenant(request, tenant), body, None)


@console_router.delete("/roles", status_code=204, response_class=Response, dependencies=[Depends(_console_manage)])
async def console_clear_role_mapping(
    request: Request,
    role: str = Query(min_length=1, max_length=ROLE_MAX_CHARS),
    tenant: str | None = _TENANT_QUERY,
) -> Response:
    return await _clear_role_mapping(permissions_of_request(request), _console_tenant(request, tenant), role, None)


@console_router.get("/users", dependencies=[Depends(_console_read)])
async def console_list_user_assignments(
    request: Request,
    user_id: str | None = Query(default=None, min_length=1, max_length=USER_ID_MAX_CHARS),
    tenant: str | None = _TENANT_QUERY,
) -> dict:
    return await _list_user_assignments(permissions_of_request(request), _console_tenant(request, tenant), user_id)


@console_router.put("/users", dependencies=[Depends(_console_manage)])
async def console_set_user_assignment(
    body: UserAssignmentIn, request: Request, tenant: str | None = _TENANT_QUERY
) -> dict:
    return await _set_user_assignment(permissions_of_request(request), _console_tenant(request, tenant), body, None)


@console_router.get("/accounts", dependencies=[Depends(_console_read)])
async def console_list_accounts(request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    """Every account of a tenant with what is recorded for it: the one read behind the console's
    Users and Service accounts lists. ``inventory`` false means the identity contributor keeps no
    inventory, and the launcher falls back to the project's plain directory."""
    evaluator = permissions_of_request(request)
    resolved = _console_tenant(request, tenant)
    records = await _inventory(request, resolved)
    known = await evaluator.store.aknown_roles(resolved)
    if records is None:
        return {
            "tenant": resolved,
            "inventory": False,
            "truncated": False,
            "accounts": [],
            "known_roles": sorted(known),
        }
    access = await evaluator.store.aall_account_access(resolved)
    direct = {uid: (grants, denies) for uid, grants, denies in await evaluator.store.aall_user_scopes(resolved)}
    # A person recorded here that the contributor keeps no row for: an application signing people
    # straight in from the launcher's assertion. Their record is still what applies to them.
    listed = {record.user_id for record in records}
    records += [
        AccountRecord(user_id=uid, tenant_key=resolved, kind=PERSON) for uid in sorted(access) if uid not in listed
    ]
    return {
        "tenant": resolved,
        "inventory": True,
        "truncated": len(records) > ACCOUNT_LIMIT,
        "accounts": [
            _account_out(record, access.get(record.user_id, AccountAccess()), *direct.get(record.user_id, ((), ())))
            for record in records[:ACCOUNT_LIMIT]
        ],
        "known_roles": sorted(known),
    }


@console_router.get("/accounts/effective", dependencies=[Depends(_console_read)])
async def console_account_effective(
    request: Request,
    user_id: str = Query(min_length=1, max_length=USER_ID_MAX_CHARS),
    tenant: str | None = _TENANT_QUERY,
    linked: bool = False,
) -> dict:
    """What one account holds in this project and why, by the evaluator's own rule — never rebuilt
    by the console. Held to a disabled or expired row, like the account itself."""
    evaluator = permissions_of_request(request)
    resolved = _console_tenant(request, tenant)
    record = await _record(request, resolved, user_id)
    if record is None and linked:
        record = AccountRecord(user_id=user_id, tenant_key=resolved, kind=PERSON)
    if record is None:
        raise HTTPException(status_code=404, detail="Unknown account")
    principal = Principal(
        user_id=record.user_id,
        tenant_key=resolved,
        email=record.email,
        roles=list(record.roles),
        kind=record.kind,
    )
    declared = evaluator.declared
    explained = await database(request).aread(lambda view: explain_in(view, declared, principal))
    held = await evaluator.scopes_for(principal)
    return {
        "user_id": record.user_id,
        "tenant": resolved,
        "scopes": sorted(held),
        "explained": [
            {"scope": entry.scope, "sources": list(entry.sources), "denied": entry.denied} for entry in explained
        ],
    }


@console_router.put("/accounts", dependencies=[Depends(_console_manage)])
async def console_set_account(body: AccountAccessIn, request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    """The console's one write to an account. A person's goes to ``account_access``; a service
    account's roles and disabled bit stay its identity contributor's (ADR 0220), so its write goes
    there. Which it is comes from the inventory's ``kind`` and nowhere else."""
    evaluator = permissions_of_request(request)
    resolved = _console_tenant(request, tenant)
    inventory = account_inventory(request.app)
    record = await _record(request, resolved, body.user_id) if inventory is not None else None
    if inventory is not None and record is None and not body.linked:
        raise HTTPException(status_code=404, detail="Unknown account")
    if record is not None and record.kind == SERVICE_ACCOUNT:
        if "expires_at" in body.model_fields_set:
            raise HTTPException(status_code=422, detail="A service account does not expire")
        registry = linked_identities(request.app)
        if not isinstance(registry, ServiceAccounts) or not record.name:
            raise HTTPException(status_code=409, detail="This project keeps no service accounts")
        # The rule a person's roles meet, because the contributor stores what it is handed.
        allowed = await evaluator.store.aknown_roles(resolved) | set(record.roles) | set(body.offered_roles)
        if unknown := sorted(set(body.roles or ()) - allowed):
            raise HTTPException(status_code=422, detail=f"unknown role(s) {unknown}")
        updated = await registry.update_service_account(
            tenant_key=resolved, name=record.name, roles=body.roles, disabled=body.disabled
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Unknown account")
        direct = await evaluator.store.auser_scopes(resolved, body.user_id)
        refreshed = AccountRecord(
            **{**record.__dict__, "roles": tuple(updated.roles), "disabled": updated.disabled},
        )
        return _account_out(refreshed, AccountAccess(), *direct)
    try:
        access = await evaluator.store.aset_account_access(
            resolved,
            body.user_id,
            roles=body.roles,
            disabled=body.disabled,
            expires_at=body.expires_at if "expires_at" in body.model_fields_set else KEEP,
            by=body.by,
            fallback_roles=record.roles if record is not None else (),
            offered_roles=body.offered_roles,
        )
    except PermissionsError as exc:
        raise _refused(exc) from exc
    direct = await evaluator.store.auser_scopes(resolved, body.user_id)
    person = record or AccountRecord(user_id=body.user_id, tenant_key=resolved, kind=PERSON)
    return _account_out(person, access, *direct)


@console_router.delete("/accounts", status_code=204, response_class=Response, dependencies=[Depends(_console_manage)])
async def console_forget_account(
    request: Request,
    user_id: str = Query(min_length=1, max_length=USER_ID_MAX_CHARS),
    tenant: str | None = _TENANT_QUERY,
) -> Response:
    """Forget what is recorded about an account removed from the directory (ADR 0147). Idempotent."""
    await permissions_of_request(request).store.aforget_account(_console_tenant(request, tenant), user_id)
    return Response(status_code=204)
