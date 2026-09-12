"""The ``/api/permissions`` routes: the caller's own scopes, and the administration of the catalog,
the role mappings and the user assignments.

Every route resolves its tenant from the caller's :class:`Principal` and **never** from the
payload: an administrator administers the tenant they are signed into, and there is nothing a
client can send to reach another. The administration routes are themselves gated on a scope —
:data:`~rb2.permissions.store.ADMIN_SCOPE`, through the same :func:`require_scope` any application
route would use — so the feature has no privileged path of its own.

Identifiers of the operated-on record travel in the query string or the JSON body, never a path
segment (ADR 0054): a scope id, a role name and a user id are all externally supplied strings.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.serve.identity import Principal, get_principal

from .evaluate import permissions_of, require_scope
from .store import (
    ADMIN_SCOPE,
    ROLE_MAX_CHARS,
    SCOPE_DESCRIPTION_MAX_CHARS,
    SCOPE_ID_MAX_CHARS,
    USER_ID_MAX_CHARS,
    LockoutError,
    PermissionsError,
    Scope,
)

router = APIRouter(prefix="/api/permissions", tags=["permissions"])

_admin = require_scope(ADMIN_SCOPE)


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


@router.get("/scopes")
async def api_list_scopes(request: Request, principal: Principal = Depends(_admin)) -> dict:
    catalog = await permissions_of(request.app).store.acatalog(principal.tenant_key)
    return {"scopes": [_scope_out(scope).model_dump() for scope in catalog.values()]}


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
    """Every mapping in force, plus the role names the panel should offer: the declared ones, the
    mapped ones, and whatever the application listed in ``register(app, role_names=...)``."""
    evaluator = permissions_of(request.app)
    mappings = await evaluator.store.arole_scopes(principal.tenant_key)
    stored = await evaluator.store.astored_roles(principal.tenant_key)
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


@router.put("/roles")
async def api_set_role_mapping(body: RoleMappingIn, request: Request, principal: Principal = Depends(_admin)) -> dict:
    """Replace what a role confers. Refused (422) for an unknown scope; refused (409) when the
    change would strip the caller of the admin scope."""
    store = permissions_of(request.app).store
    try:
        scopes = await store.aset_role_scopes(principal.tenant_key, body.role, body.scopes, actor=principal)
    except PermissionsError as exc:
        raise _refused(exc) from exc
    return RoleMappingOut(
        role=body.role, scopes=scopes, declared=body.role in store.declared.role_scopes, stored=True
    ).model_dump()


@router.delete("/roles", status_code=204, response_class=Response)
async def api_clear_role_mapping(
    request: Request,
    role: str = Query(min_length=1, max_length=ROLE_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> Response:
    """Drop the stored mapping, restoring the declared default if the role has one. A role with
    no stored row answers 404 — there was nothing to clear."""
    store = permissions_of(request.app).store
    try:
        cleared = await store.aclear_role_scopes(principal.tenant_key, role, actor=principal)
    except PermissionsError as exc:
        raise _refused(exc) from exc
    if not cleared:
        raise HTTPException(status_code=404, detail="no stored mapping for that role")
    return Response(status_code=204)


# --- user assignments ---------------------------------------------------------------------------------------


@router.get("/users")
async def api_list_user_assignments(
    request: Request,
    user_id: str | None = Query(default=None, min_length=1, max_length=USER_ID_MAX_CHARS),
    principal: Principal = Depends(_admin),
) -> dict:
    """Every user with a direct assignment in this tenant; with ``user_id``, that one user's
    (empty lists when they have none — never a 404, "nothing assigned" is a normal state)."""
    store = permissions_of(request.app).store
    if user_id is not None:
        grants, denies = await store.auser_scopes(principal.tenant_key, user_id)
        one = UserAssignmentOut(user_id=user_id, grants=sorted(grants), denies=sorted(denies))
        return {"users": [one.model_dump()]}
    rows = await store.aall_user_scopes(principal.tenant_key)
    return {
        "users": [
            UserAssignmentOut(user_id=uid, grants=sorted(grants), denies=sorted(denies)).model_dump()
            for uid, grants, denies in rows
        ]
    }


@router.put("/users")
async def api_set_user_assignment(
    body: UserAssignmentIn, request: Request, principal: Principal = Depends(_admin)
) -> dict:
    """Replace one user's direct grants and denies. Both empty removes the assignment."""
    store = permissions_of(request.app).store
    try:
        grants, denies = await store.aset_user_scopes(
            principal.tenant_key, body.user_id, body.grants, body.denies, actor=principal
        )
    except PermissionsError as exc:
        raise _refused(exc) from exc
    return UserAssignmentOut(user_id=body.user_id, grants=grants, denies=denies).model_dump()
