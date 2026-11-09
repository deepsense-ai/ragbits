"""The evaluation API: how a route, a turn or another extension asks whether a principal holds a
scope.

Three entry points, one rule (:func:`rb2.permissions.store.combine`):

- :meth:`PermissionEvaluator.has_scope` / :meth:`PermissionEvaluator.scopes_for` — the async
  question over the app's database, for anything holding a principal.
- :func:`require_scope` — the FastAPI dependency: resolves the caller through the identity seam,
  then refuses with 403 unless they hold the scope. A route gates itself with one ``Depends``.
- :func:`permitted_tools` / :class:`ScopedCapability` — the per-turn filter: a capability provider
  hands over its tool specs and a ``{tool name: scope}`` map and gets back the specs this turn's
  principal may use. Reads the scopes the turn hook published on ``ctx.extras["permissions"]``
  (:func:`scopes_of`), so it costs no extra read per provider.

Nothing here is cached. A scope is evaluated against the store on every request and every turn, so
a change an administrator saves is in force from the very next request — no session to invalidate,
no TTL to wait out. That is the revocation semantics, and it is what the reference application
lacked (its roles were cached per user for five minutes).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from rb2.db import Database
from rb2.ext import Capability, CapabilityProvider, Principal, ToolSpec
from rb2.ext.channel import AgentRuntime
from rb2.ext.identity import AccountAccess, DirectScopes, ScopeProvenance
from rb2.ext.identity import scopes_of as core_scopes_of

from .store import (
    EXTENSION_ID,
    Declarations,
    PermissionStore,
    catalog_in,
    effective_roles_in,
    role_scopes_in,
    user_scopes_in,
)

if TYPE_CHECKING:
    from fastapi import Request

logger = logging.getLogger("serve")

#: Attribute the declarations are parked on by the deprecated ``register()``. Not a module global: two apps in one
#: process (tests, an embedding host) must not see each other's catalogs.
REGISTRY_ATTR = "_ragbits_permissions_registration"


class PermissionEvaluator:
    """The async question, bound to one database and one set of declarations."""

    def __init__(self, db: Database, declared: Declarations) -> None:
        self.store = PermissionStore(db, declared)

    @property
    def declared(self) -> Declarations:
        return self.store.declared

    async def scopes_for(self, principal: Principal) -> frozenset[str]:
        """Every scope ``principal`` holds right now."""
        return await self.store.aeffective_scopes(principal)

    async def has_scope(self, principal: Principal, scope: str) -> bool:
        return scope in await self.scopes_for(principal)

    async def account_access(self, tenant_key: str, user_id: str) -> AccountAccess:
        """What is recorded for an account right now (ADR 0222), uncached: for a path with no identity
        walk to do this for it — an MCP bearer, a scheduled run."""
        return await self.store.aaccount_access(tenant_key, user_id)

    async def provision_account(
        self, tenant_key: str, user_id: str, roles: Iterable[str], source: str
    ) -> AccountAccess:
        """Record an account's first roles, once; an account that has a record keeps it exactly."""
        return await self.store.aprovision_account(tenant_key, user_id, roles, source)


def explain_in(view: Any, declared: Declarations, principal: Principal) -> list[ScopeProvenance]:
    """Why ``principal`` holds each scope, by the same inputs :func:`effective_scopes_in` combines."""
    catalog = catalog_in(view, declared, principal.tenant_key)
    if principal.anonymous:
        return [ScopeProvenance(scope, ("anonymous",)) for scope in catalog]
    grants, denies = user_scopes_in(view, principal.tenant_key, principal.user_id) if principal.user_id else ((), ())
    mappings = role_scopes_in(view, declared, principal.tenant_key)
    roles, admitted = effective_roles_in(view, principal)
    if not admitted:
        return []  # disabled or expired: nothing is held, and nothing here would explain otherwise
    explained = []
    for scope in sorted(set(catalog) | set(denies)):
        sources = [f"role {role}" for role in sorted(roles) if scope in mappings.get(role, ())]
        if scope in grants:
            sources.append("direct grant")
        if scope not in catalog:
            sources = []  # out of the catalog: nothing confers it
        if sources or scope in denies:
            explained.append(ScopeProvenance(scope, tuple(sources), denied=scope in denies))
    return explained


class DeclaredScopeSource:
    """This extension as core's :class:`rb2.core.scopes.ScopeSource` — the request-path answer.

    Bound to the declarations rather than to a database, because the database is the app's and
    arrives per call: core hands over the one it is serving the request with, which is also what
    keeps this honest under a test that swaps the database between requests.

    Nothing is cached here for the reason nothing is cached anywhere in this extension: a scope is
    evaluated against the store on every request, so an administrator's change is in force from the
    very next one.
    """

    def __init__(self, hooks: Any) -> None:
        # The hooks object, not the declarations it holds: `configure` replaces `declared` after
        # this is built, and reading through the holder is what makes a registration made in the
        # app's main file reach a source resolved at boot.
        self._hooks = hooks

    async def scopes_for(self, principal: Principal, db: Database) -> frozenset[str]:
        return await PermissionEvaluator(db, self._declared()).scopes_for(principal)

    async def set_user_grants(self, tenant_key: str, user_id: str, scopes: Sequence[str], db: Database) -> None:
        """Core's :class:`rb2.core.scopes.ScopeGrants`: one person's direct grants, replaced whole
        and with no deny left over — what the developer sign-in records (ADR 0167). An unknown
        scope is the store's :class:`~rb2.permissions.store.PermissionsError`."""
        await PermissionStore(db, self._declared()).aset_user_scopes(tenant_key, user_id, scopes, [])

    async def direct_scopes(self, tenant_key: str, user_id: str, db: Database) -> DirectScopes:
        """Core's :class:`rb2.core.scopes.ScopeAdministration`: one account's direct grants and
        denies, as stored — never derived from what it holds in effect."""
        grants, denies = await PermissionStore(db, self._declared()).auser_scopes(tenant_key, user_id)
        return DirectScopes(granted=grants, denied=denies)

    async def update_direct_scopes(
        self,
        tenant_key: str,
        user_id: str,
        db: Database,
        *,
        granted: Sequence[str] | None = None,
        denied: Sequence[str] | None = None,
    ) -> DirectScopes:
        """Replace the halves given, keep the rest, in one transaction; an unknown scope or one both
        granted and denied is the store's :class:`~rb2.permissions.store.PermissionsError` (a
        ``ValueError``), with nothing written."""
        grants, denies = await PermissionStore(db, self._declared()).aupdate_user_scopes(
            tenant_key, user_id, grants=granted, denies=denied
        )
        return DirectScopes(granted=frozenset(grants), denied=frozenset(denies))

    async def role_names(self, tenant_key: str, db: Database) -> frozenset[str]:
        return await PermissionStore(db, self._declared()).aknown_roles(tenant_key)

    async def account_access(self, tenant_key: str, user_id: str, db: Database) -> AccountAccess:
        """Core's :class:`rb2.core.scopes.AccountAuthority`: what is recorded for an account."""
        return await PermissionStore(db, self._declared()).aaccount_access(tenant_key, user_id)

    async def provision_account(
        self, tenant_key: str, user_id: str, roles: Sequence[str], source: str, db: Database
    ) -> AccountAccess:
        return await PermissionStore(db, self._declared()).aprovision_account(tenant_key, user_id, roles, source)

    async def explain_scopes(self, principal: Principal, db: Database) -> list[ScopeProvenance]:
        """Core's :class:`rb2.core.scopes.ScopeExplanation` (ADR 0209): this extension's own rule
        — :func:`~rb2.permissions.store.combine` over the role mappings in force and the stored
        grants and denies — taken apart, read from one snapshot, so each entry says which role or
        grant confers the scope and whether a deny withholds it."""
        declared = self._declared()
        return await db.aread(lambda view: explain_in(view, declared, principal))

    def _declared(self) -> Declarations:
        declared = getattr(self._hooks, "declared", None)
        return declared if isinstance(declared, Declarations) else Declarations.build()


def _declared_in(extensions: Mapping[str, Any]) -> Declarations:
    extension = extensions.get(EXTENSION_ID)
    declared = getattr(extension.turn.hooks, "declared", None) if extension is not None else None
    return declared if isinstance(declared, Declarations) else Declarations.build()


def declarations_of(app: Any) -> Declarations:
    """The declarations in force for a built app, read off the extension the app resolved at build
    time — the same object whose ``configure`` hook read the application's ``permissions(...)`` (or
    deprecated ``register()``). Empty declarations (the admin scope alone) for an app that never
    declared any."""
    return _declared_in(getattr(app.state, "extensions", None) or {})


def permissions_for(runtime: AgentRuntime) -> PermissionEvaluator:
    """Bind the feature service to a live runtime without an HTTP app or state lookup."""
    database = runtime.db
    extension = runtime.extensions.get(EXTENSION_ID)
    declared = getattr(extension.hooks, "declared", None) if extension is not None else None
    if not isinstance(declared, Declarations):
        raise RuntimeError("The runtime has no configured permissions feature")
    return PermissionEvaluator(database, declared)


def permissions_of(app: Any) -> PermissionEvaluator:
    """The evaluator for a built FastAPI app — what a route or another extension's route asks."""
    return PermissionEvaluator(app.state.db, declarations_of(app))


def permissions_of_request(request: Request) -> PermissionEvaluator:
    """The evaluator for the server a request reached — what a route asks (ADR 0256: the database
    and the resolved extensions through ``rb2.ext.http``, not ``app.state``)."""
    from rb2.ext.http import database, runtime

    return PermissionEvaluator(database(request), _declared_in(runtime(request).extensions))


async def has_scope(request: Request, principal: Principal, scope: str) -> bool:
    """Module-level convenience over :func:`permissions_of_request` for code that holds a request."""
    return await permissions_of_request(request).has_scope(principal, scope)


def require_scope(scope: str) -> Callable[..., Awaitable[Principal]]:
    """A FastAPI dependency that yields the caller's :class:`Principal` if they hold ``scope`` and
    refuses otherwise: 401 when nobody is signed in (the identity seam's answer), 403 when someone
    is and lacks the scope. The refusal names the scope — the caller is authenticated, and "ask an
    administrator for X" is what they need to hear."""
    from fastapi import Depends, HTTPException
    from fastapi import Request as _Request
    from rb2.ext.http import get_principal

    async def dependency(request, principal=Depends(get_principal)):  # type: ignore[no-untyped-def]
        if not await permissions_of_request(request).has_scope(principal, scope):
            raise HTTPException(status_code=403, detail=f"scope {scope!r} required")
        return principal

    # Real annotations, set by hand: this module's `from __future__ import annotations` would leave
    # FastAPI a string it cannot resolve for `Request` (imported under TYPE_CHECKING only), and an
    # unresolved parameter is read as a request body — every caller would 422.
    dependency.__annotations__ = {"request": _Request, "principal": Principal, "return": Principal}
    dependency.__name__ = f"require_scope[{scope}]"
    return dependency


# --- the per-turn half ------------------------------------------------------------------------------


def scopes_of(ctx: Any) -> frozenset[str] | None:
    """The scopes the turn hook published for this turn, or ``None`` when it did not run — the
    extension is not in this agent's roster, or the read failed. ``None`` and "no scopes" are kept
    apart on purpose: a caller that wants to fail closed treats both as empty, one that wants to
    fall back to its own read can tell the difference.

    The read itself is core's (:func:`rb2.core.scopes.scopes_of`), because an extension that may
    not import this package still has to be able to make it — this is the same function under the
    name this extension's own callers already use.
    """
    return core_scopes_of(ctx)


def permitted_tools(
    scopes: Collection[str] | None,
    tools: Iterable[ToolSpec],
    requirements: Mapping[str, str],
    *,
    default_scope: str | None = None,
) -> list[ToolSpec]:
    """The subset of ``tools`` a principal holding ``scopes`` may be offered.

    ``requirements`` maps a tool name to the scope it needs; a key ending in ``*`` is a prefix and
    covers every tool under it (``"hubspot__*"``), the way the reference application gated a whole
    MCP namespace at once. An exact entry beats a prefix. A tool no entry covers is offered freely
    unless ``default_scope`` names what it needs instead — the reference application's MCP policy
    denied unknown tools, and this is how to reproduce that.

    ``scopes=None`` (the hook did not run) is treated as no scopes: a gated tool is withheld rather
    than leaked because a roster skipped the extension.
    """
    held = frozenset(scopes or ())
    prefixes = sorted(((k[:-1], v) for k, v in requirements.items() if k.endswith("*")), key=lambda p: -len(p[0]))
    kept: list[ToolSpec] = []
    for spec in tools:
        needed = requirements.get(spec.name)
        if needed is None:
            needed = next((scope for prefix, scope in prefixes if spec.name.startswith(prefix)), default_scope)
        if needed is None or needed in held:
            kept.append(spec)
    return kept


class ScopedCapability:
    """A :class:`CapabilityProvider` wrapped so that its tools face :func:`permitted_tools` before
    the model sees them. Context blocks pass through untouched — a scope gates what the model may
    *do*, and a provider that wants to gate what it *says* filters its own blocks.

    Reads the turn's scopes from the slot the extension's hook filled. If the slot is missing —
    the extension is not in this agent's roster — every gated tool is withheld and a warning names
    the roster, once per provider: a filter that silently let everything through when its input
    was absent would be worse than no filter.
    """

    def __init__(
        self,
        inner: CapabilityProvider,
        requirements: Mapping[str, str],
        *,
        default_scope: str | None = None,
    ) -> None:
        self._inner = inner
        self._requirements = dict(requirements)
        self._default_scope = default_scope
        self._warned = False

    async def for_turn(self, ctx: Any, db: Database) -> Capability:
        capability = await self._inner.for_turn(ctx, db)
        scopes = scopes_of(ctx)
        if scopes is None and not self._warned:
            self._warned = True
            logger.warning(
                "ScopedCapability over %s found no scopes on the turn (agent %r) — is the %r extension in "
                "this agent's roster? Every gated tool is withheld until it is.",
                type(self._inner).__name__,
                getattr(ctx, "agent_name", None),
                EXTENSION_ID,
            )
        return Capability(
            tools=permitted_tools(scopes, capability.tools, self._requirements, default_scope=self._default_scope),
            context=capability.context,
        )
