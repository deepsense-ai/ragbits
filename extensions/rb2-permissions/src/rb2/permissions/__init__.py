"""Customizable scopes and permissions for the ragbits serving layer — a serve extension.

A *scope* is a named permission an application's routes and tools gate on. Who holds one is
decided three ways, combined by one rule (ADR 0103): the roles on the principal map to scopes, a
user may be granted a scope directly, and a user may be denied one directly — and a deny wins.
Installing this distribution contributes the ``permissions/*`` tables, the ``/api/permissions``
routes, the launcher-only ``/api/console/permissions`` routes the launcher console administers
the catalog through (ADR 0107), a ``before_turn`` hook that publishes the caller's scopes to the
turn, and the ``features.permissions`` announcement scope-aware chat plugins read.

An application declares its catalog and its defaults once, in ``app.configure`` (ADR 0258)::

    from rb2.permissions import permissions

    app.configure([
        permissions(
            scopes=[("reports:read", "Read the reporting dashboards"), ("tools:hubspot", "Use HubSpot tools")],
            roles={"manager": ["reports:read"]},
            tenants=["acme"],
        )
    ])

and gates with the evaluation API::

    from rb2.permissions import require_scope, permitted_tools, scopes_of

    @router.get("/api/reports", dependencies=[Depends(require_scope("reports:read"))])
    async def reports(): ...

    class Tools:
        async def for_turn(self, ctx, db):
            return Capability(tools=permitted_tools(scopes_of(ctx), specs, {"hubspot__*": "tools:hubspot"}))

**Bootstrap.** ``permissions:admin`` is always in the catalog and is what the ``/api/permissions``
administration routes require. By default it is held by the ``admin`` role — ``rb2-auth``'s
administrator role, assigned from the launcher console — so the first administrator is whoever
the operator made one, never a magic first sign-in. Under the no-auth escape hatch the anonymous
dev principal holds every scope. The launcher console reaches the same catalog through its own
signed relay and needs no project principal at all: an operator holding the launcher's
``project_scopes.manage`` permission edits mappings and assignments from there.

Without that declaration the extension still runs: the catalog is the admin scope alone, and the
routes accept custom scopes an administrator adds by hand.
"""

from __future__ import annotations

import logging
import warnings
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from rb2.db import Database
from rb2.ext import (
    Console,
    ConsolePermission,
    Data,
    Erasure,
    Extension,
    Policy,
    Server,
    Turn,
    TurnHooks,
    WebSurface,
)

from .evaluate import (
    REGISTRY_ATTR,
    DeclaredScopeSource,
    PermissionEvaluator,
    ScopedCapability,
    declarations_of,
    has_scope,
    permissions_for,
    permissions_of,
    permissions_of_request,
    permitted_tools,
    require_scope,
    scopes_of,
)
from .store import (
    ADMIN_ROLE,
    ADMIN_SCOPE,
    EXTENSION_ID,
    SCHEMA,
    Declarations,
    LockoutError,
    PermissionsError,
    PermissionStore,
    Scope,
    combine,
    erase_tenant,
)

logger = logging.getLogger("serve")


def register(
    app: Any,
    *,
    scopes: Iterable[tuple[str, str] | Scope | str] = (),
    roles: Mapping[str, Iterable[str]] | None = None,
    role_names: Iterable[str] = (),
    tenants: Iterable[str] = (),
) -> None:
    """Deprecated (ADR 0258): configure ``permissions(...)`` in ``app.configure([...])`` instead."""
    warnings.warn(
        "rb2.permissions.register(app, ...) is deprecated — configure permissions(...) in "
        "app.configure([...]) (ADR 0258)",
        DeprecationWarning,
        stacklevel=2,
    )
    _register(app, scopes=scopes, roles=roles, role_names=role_names, tenants=tenants)


def _register(
    app: Any,
    *,
    scopes: Iterable[tuple[str, str] | Scope | str] = (),
    roles: Mapping[str, Iterable[str]] | None = None,
    role_names: Iterable[str] = (),
    tenants: Iterable[str] = (),
) -> None:
    """Declare this app's scope catalog, default role mappings and console tenants.

    ``scopes`` are ``(id, description)`` pairs (or :class:`Scope` objects, or bare ids); ``roles``
    maps a role name to the scopes it confers by default — a stored mapping an administrator saves
    later replaces the default for that role. ``role_names`` lists further roles the console should
    offer even before anything maps them (``rb2.auth.declared_roles()`` is the natural source).
    ``tenants`` names the tenants the launcher console administers, the default first — the same
    keys the application's identity provider signs users in under. Left empty, the console
    administers the deployment's default tenant (``RAGBITS_TENANT_ID``).

    Call before ``app.fastapi()``: the extension reads it in its ``configure`` hook. Registration-time
    and order-independent, like ``rb2.settings._register``. Raises :class:`PermissionsError` at the
    call for a malformed id or a mapping naming an undeclared scope.
    """
    declared = Declarations.build(scopes, roles, role_names, tenants)
    previous = getattr(app, REGISTRY_ATTR, None)
    if previous is not None and previous != declared:
        raise ValueError("Conflicting permissions declarations")
    setattr(app, REGISTRY_ATTR, declared)


class _PermissionHooks(TurnHooks):
    """Publishes the caller's scopes before the turn, for capability providers and agent code.

    ``declared`` starts as the bare defaults and is replaced by :func:`_configure` when the app
    registered a catalog. **This method must not raise**: the hook loop swallows per-hook
    exceptions, and a missing slot is what :func:`scopes_of` reports as ``None`` — the fail-closed
    answer every consumer is told to treat as "no scopes".
    """

    def __init__(self) -> None:
        self.declared: Declarations = Declarations.build()

    async def before_turn(self, ctx: Any, db: Database) -> None:
        principal = ctx.principal
        if principal is None:
            return
        try:
            scopes = await PermissionEvaluator(db, self.declared).scopes_for(principal)
        except Exception:
            logger.exception("could not read the caller's scopes — this turn sees none")
            return
        ctx.extras[EXTENSION_ID] = {"scopes": sorted(scopes), "roles": sorted(principal.roles)}


def permissions(
    *,
    scopes: Iterable[tuple[str, str] | Scope | str] = (),
    roles: Mapping[str, Iterable[str]] | None = None,
    role_names: Iterable[str] = (),
    tenants: Iterable[str] = (),
    workspace_entry: bool = True,
) -> Extension:
    """The scope catalog, configured — hand it to ``app.configure([...])`` (ADR 0131, ADR 0258). The
    keywords are :func:`register`'s. ``workspace_entry=False`` drops the
    *Admin console* entry, for an application that offers its own way there (ADR 0248)."""
    return extension(
        declarations=Declarations.build(scopes, roles, role_names, tenants), workspace_entry=workspace_entry
    )


def extension(*, declarations: Declarations | None = None, workspace_entry: bool = True) -> Extension:
    from .router import console_router, router

    hooks = _PermissionHooks()
    # A catalog handed to the factory is in force from here, not from `configure`: an app built by
    # `build_fastapi_app` (a test, an embedding host) never calls that hook, and a catalog that only
    # landed sometimes made every grant against it read as a scope outside the catalog — held by
    # nobody, for a reason nothing said out loud.
    if declarations is not None:
        hooks.declared = declarations

    def _configure(app: Any) -> None:
        registered = getattr(app, REGISTRY_ATTR, None)
        if declarations is not None and registered is not None and declarations != registered:
            raise ValueError("Conflicting permissions factory and registration")
        hooks.declared = declarations or registered or Declarations.build()

    def _config() -> dict:
        # Static and public (the endpoint is unauthenticated): the feature is on and this is the
        # scope a scope-aware plugin asks `/me` about. The catalog itself is not published — it
        # would tell an anonymous visitor how this deployment's access is carved up (the reasoning
        # of ADR 0074).
        return {"enabled": True, "admin_scope": ADMIN_SCOPE, "workspace_entry": bool(workspace_entry)}

    return Extension(
        EXTENSION_ID,
        turn=Turn(hooks=hooks),
        data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)),
        server=Server(routers=[router, console_router], config=_config, configure=_configure),
        console=Console(
            permissions=(
                ConsolePermission("admin:permissions:read", "Read project scopes"),
                ConsolePermission("admin:permissions:manage", "Manage project scopes"),
            )
        ),
        # Who answers "what may this caller reach" for a route (ADR 0103, ADR 0143). The per-turn
        # half is the hook above; this is the same rule for code that holds a request rather than a
        # turn — a gated connection's Connect button, which must refuse before the third party is
        # touched rather than after the grant is stored.
        policy=Policy(scope_source=lambda: DeclaredScopeSource(hooks)),
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = [
    "ADMIN_ROLE",
    "ADMIN_SCOPE",
    "EXTENSION_ID",
    "Declarations",
    "DeclaredScopeSource",
    "LockoutError",
    "PermissionEvaluator",
    "PermissionStore",
    "PermissionsError",
    "Scope",
    "ScopedCapability",
    "combine",
    "declarations_of",
    "extension",
    "has_scope",
    "permissions",
    "permissions_for",
    "permissions_of",
    "permissions_of_request",
    "permitted_tools",
    "register",
    "require_scope",
    "scopes_of",
]
