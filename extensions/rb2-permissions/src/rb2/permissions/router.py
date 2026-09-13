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
the application declared (``register(app, tenants=...)``), and administers that one. The console
never reaches these routes directly: the launcher gates them on its own ``project_scopes.read`` /
``project_scopes.manage`` permissions and relays. Both routers run the same bodies, so what the
console shows is what a signed-in administrator would see.

Identifiers of the operated-on record travel in the query string or the JSON body, never a path
segment (ADR 0054): a scope id, a role name and a user id are all externally supplied strings.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.serve.identity import Principal, get_principal
from rb2.serve.launcher import launcher_only

from .evaluate import PermissionEvaluator, permissions_of, require_scope
from .store import (
    ADMIN_SCOPE,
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
    #: Code declares a default for this role (``register(app, roles=...)`` or the admin role).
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
    scopes = await permissions_of(request.app).scopes_for(principal)
    return {"scopes": sorted(scopes), "roles": sorted(principal.roles), "admin": ADMIN_SCOPE in scopes}


# --- the catalog ---------------------------------------------------------------------------------------


async def _list_scopes(evaluator: PermissionEvaluator, tenant: str) -> dict:
    catalog = await evaluator.store.acatalog(tenant)
    return {"scopes": [_scope_out(scope).model_dump() for scope in catalog.values()]}


async def _list_role_mappings(evaluator: PermissionEvaluator, tenant: str) -> dict:
    """Every mapping in force, plus the role names the console should offer: the declared ones,
    the mapped ones, and whatever the application listed in ``register(app, role_names=...)``."""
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
    return await _list_scopes(permissions_of(request.app), principal.tenant_key)


@router.post("/scopes", status_code=201)
async def api_add_scope(body: NewScope, request: Request, principal: Principal = Depends(_admin)) -> dict:
    """Add a custom scope to this tenant's catalog. 409 when the id is taken — by a row or by a
    declared scope, which the panel shows alike."""
    store = permissions_of(request.app).store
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
    store = permissions_of(request.app).store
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
    return await _list_role_mappings(permissions_of(request.app), principal.tenant_key)


@router.put("/roles")
async def api_set_role_mapping(body: RoleMappingIn, request: Request, principal: Principal = Depends(_admin)) -> dict:
    return await _set_role_mapping(permissions_of(request.app), principal.tenant_key, body, principal)


@router.delete("/roles", status_code=204, response_class=Response)
async def api_clear_role_mapping(
    request: Request,
    role: str = Query(min_length=1, max_length=ROLE_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> Response:
    return await _clear_role_mapping(permissions_of(request.app), principal.tenant_key, role, principal)


# --- user assignments ---------------------------------------------------------------------------------------


@router.get("/users")
async def api_list_user_assignments(
    request: Request,
    user_id: str | None = Query(default=None, min_length=1, max_length=USER_ID_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> dict:
    return await _list_user_assignments(permissions_of(request.app), principal.tenant_key, user_id)


@router.put("/users")
async def api_set_user_assignment(
    body: UserAssignmentIn, request: Request, principal: Principal = Depends(_admin)
) -> dict:
    return await _set_user_assignment(permissions_of(request.app), principal.tenant_key, body, principal)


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
    known = permissions_of(request.app).declared.console_tenants()
    if tenant is None:
        return known[0]
    if tenant not in known:
        raise HTTPException(status_code=422, detail=f"unknown tenant {tenant!r}; declared: {list(known)}")
    return tenant


_TENANT_QUERY: Any = Query(default=None, min_length=1, max_length=TENANT_MAX_CHARS)


@console_router.get("/tenants", dependencies=[Depends(_console_read)])
async def console_tenants(request: Request) -> dict:
    """The tenants the console may administer, the default first — what its picker offers."""
    known = permissions_of(request.app).declared.console_tenants()
    return {"tenants": list(known), "default": known[0]}


@console_router.get("/scopes", dependencies=[Depends(_console_read)])
async def console_list_scopes(request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    """The catalog as the console shows it — read-only there: a declared scope is the
    application's code, and a custom one is added from the chat side's own routes, if at all."""
    return await _list_scopes(permissions_of(request.app), _console_tenant(request, tenant))


@console_router.get("/roles", dependencies=[Depends(_console_read)])
async def console_list_role_mappings(request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    return await _list_role_mappings(permissions_of(request.app), _console_tenant(request, tenant))


@console_router.put("/roles", dependencies=[Depends(_console_manage)])
async def console_set_role_mapping(body: RoleMappingIn, request: Request, tenant: str | None = _TENANT_QUERY) -> dict:
    return await _set_role_mapping(permissions_of(request.app), _console_tenant(request, tenant), body, None)


@console_router.delete("/roles", status_code=204, response_class=Response, dependencies=[Depends(_console_manage)])
async def console_clear_role_mapping(
    request: Request,
    role: str = Query(min_length=1, max_length=ROLE_MAX_CHARS),
    tenant: str | None = _TENANT_QUERY,
) -> Response:
    return await _clear_role_mapping(permissions_of(request.app), _console_tenant(request, tenant), role, None)


@console_router.get("/users", dependencies=[Depends(_console_read)])
async def console_list_user_assignments(
    request: Request,
    user_id: str | None = Query(default=None, min_length=1, max_length=USER_ID_MAX_CHARS),
    tenant: str | None = _TENANT_QUERY,
) -> dict:
    return await _list_user_assignments(permissions_of(request.app), _console_tenant(request, tenant), user_id)


@console_router.put("/users", dependencies=[Depends(_console_manage)])
async def console_set_user_assignment(
    body: UserAssignmentIn, request: Request, tenant: str | None = _TENANT_QUERY
) -> dict:
    return await _set_user_assignment(permissions_of(request.app), _console_tenant(request, tenant), body, None)
