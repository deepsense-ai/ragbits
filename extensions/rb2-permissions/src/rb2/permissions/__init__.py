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


class _PermissionHooks(TurnHooks):
    """Publishes the caller's scopes before the turn, for capability providers and agent code.

    **This method must not raise**: the hook loop swallows per-hook
    exceptions, and a missing slot is what :func:`scopes_of` reports as ``None`` — the fail-closed
    answer every consumer is told to treat as "no scopes".
    """

    def __init__(self, declared: Declarations) -> None:
        self.declared = declared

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
    """The scope catalog, configured — hand it to ``app.configure([...])`` (ADR 0131, ADR 0258).

    ``scopes`` accepts ids, (id, description) pairs, or Scope objects. ``roles`` maps role names
    to their default scopes. ``role_names`` lists additional roles for the console to offer.
    ``tenants`` lists the tenants the console administers, default first. An empty list uses
    the deployment default. ``workspace_entry=False`` hides the *Admin console* entry (ADR 0248)."""
    return extension(
        declarations=Declarations.build(scopes, roles, role_names, tenants), workspace_entry=workspace_entry
    )


def extension(*, declarations: Declarations | None = None, workspace_entry: bool = True) -> Extension:
    from .router import console_router, router

    hooks = _PermissionHooks(declarations or Declarations.build())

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
        server=Server(routers=[router, console_router], config=_config),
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
    "require_scope",
    "scopes_of",
]
