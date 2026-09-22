"""Resolve a turn's connections to bound tool specs — the connections producer's turn path.

An app declares connections and their tool classes on the extension's catalog object
(``connections().add(...)`` + ``.tools(...)``). This module is the single place that, for one
turn's identity, asks each declared connection's resolver for a usable credential — generically,
through the ``CredentialResolver``/``Connectable`` protocols, never assuming OAuth2 or any
particular provider — instantiates the tool class with it, and binds each described tool to that
instance as a :class:`rb2.core.tools.ToolSpec`.

The credential never leaves this function: it is baked into the instance *before* any adapter sees
it, so the per-SDK edges only ever re-shape an already-authenticated method into their SDK's native
tool — they never touch auth. That split is why a tool class written once runs on every SDK.

Everything about a tool that does not need a credential — discovery, the qualified name, the JSON
Schema, boot-time validation, the guarded handler — is core's (:mod:`rb2.core.tools`, promoted
from here by ADR 0038) and is re-exported below for producers that learned the old path.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rb2.core.tools import (
    ToolDescriptor,
    ToolSpec,
    UnsupportedAnnotation,
    bind,
    describe_tools,
    validation_errors,
)

from .base import Connectable, ConnectionCatalog, ConnectionSpec
from .store import ConnectionGrantStore

if TYPE_CHECKING:
    from rb2.core.registration import UserContext

logger = logging.getLogger(__name__)

__all__ = [
    "ConnectedTool",
    "authorized_for",
    "ToolDescriptor",
    "ToolSpec",
    "UnsupportedAnnotation",
    "connection_credential",
    "describe_tools",
    "resolve_connected_tools",
    "validation_errors",
]


@dataclass(frozen=True)
class ConnectedTool:
    """Every tool one connection contributes for this turn, already authenticated."""

    connection_id: str
    specs: list[ToolSpec]


def authorized_for(spec: ConnectionSpec, scopes: Collection[str] | None) -> bool:
    """Whether this identity may use this connection at all — the administrator's half of the answer.

    A connection with no ``required_scope`` is open to anyone signed in, which is what every
    connection was before ADR 0074, so an app that declares none behaves exactly as it did.

    Reads **scopes** and never ``groups`` or ``roles``. They are different provenances: a scope is
    what this project's own administrator granted, through whatever roles they built (ADR 0103), a
    group is whatever the identity provider said, and only the first is this deployment's to decide
    (ADR 0073). ``groups`` is the field already plumbed everywhere, which is exactly why the
    distinction has to be stated here rather than left to whoever next touches this line.

    Takes the scopes rather than the identity they came from, because the two callers hold different
    objects — the turn path a ``UserContext``, the routes a ``Principal`` — and a gate that each of
    them adapts to is a gate with two implementations waiting to happen.

    ``None`` — nobody answered the question, because no extension decides scopes here — is refused
    for a gated connection and allowed for an ungated one. That is the fail-closed direction, and it
    matches what ``_credential_for`` already does with a missing scope key: a deployment that cannot
    say what anybody holds has not granted this to anybody.
    """
    if spec.required_scope is None:
        return True
    return scopes is not None and spec.required_scope in scopes


async def _credential_for(
    spec: ConnectionSpec,
    *,
    connection_id: str,
    user_context: UserContext,
    store: ConnectionGrantStore,
) -> str | None:
    """This identity's usable credential for one declared connection — refreshed first if stale.

    The single implementation of "what does this identity have for this connection", shared by both
    public entry points below. It is one function rather than two copies because the rule in the
    middle is a security rule: an identity with no ``scope_key`` must never become a lookup key. A
    second copy of that is a second place for it to drift.

    ``None`` means *not connected right now* — no scope, no grant, revoked, or unrefreshable — and is
    logged at the level that fits: a missing scope is a caller mistake worth a warning, a missing
    grant is the ordinary state of a connection nobody has connected yet.

    Propagates whatever a resolver raises; the two callers want different handling, and neither wants
    a bug swallowed here.
    """
    scope_key = spec.resolver.scope_key_for(user_id=user_context.user_id or "", tenant_id=user_context.tenant_id)
    if not scope_key:
        # An unidentified caller is not a scope. Coercing a missing user_id to "" would make it a
        # real, valid lookup key — and any grant ever written under an empty scope would then be
        # handed to whoever showed up without an identity.
        logger.warning(
            "Connection %s has no scope_key for this identity (user_id=%r, tenant_id=%r) — not connected",
            connection_id,
            user_context.user_id,
            user_context.tenant_id,
        )
        return None
    # Only a `Connectable` resolver has a grant row to read; a static API key has nothing stored.
    grant = await store.get_grant(scope_key, connection_id) if isinstance(spec.resolver, Connectable) else None
    credential = await spec.resolver.resolve(grant, store=store, scope_key=scope_key, connection_id=connection_id)
    if credential is None:
        logger.info("Connection %s is not connected or unavailable for %s", connection_id, scope_key)
    return credential


async def connection_credential(
    catalog: ConnectionCatalog | None, connection_id: str, user_context: UserContext | None
) -> str | None:
    """The live credential for **one** connection and this identity — refreshed first if stale.

    :func:`resolve_connected_tools` is the right seam when a connection unlocks tools *this*
    framework builds: it never hands the credential out, closing it over inside each handler. But it
    only ever visits connections with a registered tool class, so an application whose own,
    pre-existing client already knows how to call the provider has no way to reach the token it just
    made the user grant — the Connect button works, the panel says "connected", and nothing happens.

    That is this function. It is the deliberate escape hatch for an app bringing its own client
    (typically one ported from an earlier framework), and it is why the credential is returned rather
    than closed over: the caller owns the request from here. Declare such a connection with
    ``add(..., credential_only=True)``, which is how the app tells the boot check this exists.

    Returns ``None`` and never raises: the connection is undeclared, the caller has no identity, the
    grant is absent/revoked/unrefreshable, or the resolver itself failed. Every one of those means
    "not connected right now", which a caller — typically deep inside an app's own client, where an
    exception would take out an unrelated request — must degrade on rather than treat as an error.
    """
    if catalog is None or user_context is None:
        return None
    # The whole body is guarded, not just the resolver call: this is called from inside an app's own
    # client, mid-request, where an exception would take out an unrelated turn. That covers a
    # third-party catalog or resolver's bug, and a catalog whose lifespan never captured a database
    # (``database()`` raises) — none of which the caller can do anything about beyond degrading.
    try:
        spec = catalog.connections().get(connection_id)
        if spec is None:
            # Almost always a typo against add(...), and invisible otherwise: the caller would just
            # degrade forever, exactly as if the user had never connected.
            logger.warning("No connection %r is declared — call add(%r, ...) first", connection_id, connection_id)
            return None
        if not authorized_for(spec, user_context.scopes if user_context else None):
            # The same gate as the tool path. This entry point exists for an app calling a provider
            # with its own client, which is precisely a path that would otherwise route around the
            # administrator's decision — the credential would be handed out and the app would use it.
            logger.info(
                "Connection %s needs scope %r, which this identity does not hold", connection_id, spec.required_scope
            )
            return None
        store = ConnectionGrantStore(catalog.database(), tenant_id=user_context.tenant_id)
        return await _credential_for(spec, connection_id=connection_id, user_context=user_context, store=store)
    except Exception:
        logger.exception("Resolving the credential for connection %s failed", connection_id)
        return None


async def resolve_connected_tools(
    catalog: ConnectionCatalog | None, user_context: UserContext | None
) -> list[ConnectedTool]:
    """Resolve every currently-usable connection for this identity into neutral tool descriptors.

    ``catalog`` is any :class:`~rb2.connections.base.ConnectionCatalog` — in practice the
    :class:`~rb2.connections.ConnectionsExtension` the app declared its connections on. For each
    registered class: ask that connection's
    resolver for a credential (fetching its stored grant first, only when the resolver is
    ``Connectable`` — a non-interactive resolver like a static API key has no grant row to fetch),
    instantiate the class with it, and bind its described tools to that instance. A resolver reporting
    ``None`` — not connected, or a revoked/unrefreshable grant — is silently skipped, so one broken or
    absent connection never breaks an otherwise-fine turn.

    Returns ``[]`` when there is no identity, no registered classes, **or no catalog at all**.

    That last case is the shape an app takes when its connections are optional: it declares them only
    when their provider is configured (``if GOOGLE_CONFIGURED: conns = connections()``) and otherwise
    holds ``None``. Every agent then still calls this on every turn, and raising made the *absence* of
    an optional capability a crash mid-turn — which every adapter inherited, since all four edges
    funnel through here. It also disagreed with :func:`connection_credential`, which takes the same
    argument and answers ``None``; that asymmetry is what let one bug reach four adapters at once.
    Answering "no tools, then" is both the useful answer and the one the sibling already gives.

    The credential is never returned — it lives only for the duration of ``cls(credential)`` and is
    then closed over inside each spec's ``handler``.
    """
    if catalog is None or user_context is None:
        return []
    classes = catalog.connection_tool_classes()
    if not classes:
        return []

    declared = catalog.connections()
    resolved: list[ConnectedTool] = []
    # The grant store rides the catalog's own Database handle (captured from ``app.state.db`` by
    # the extension lifespan) — no per-turn connection to open; the store's coroutines run their
    # transactions on a worker thread themselves. It carries this turn's tenant, so a refresh
    # written mid-turn names its scope (ADR 0033) — but never the conversation: a grant outlives
    # every conversation, and naming one would put it inside that conversation's erase.
    store = ConnectionGrantStore(catalog.database(), tenant_id=user_context.tenant_id)
    for connection_id, cls in classes.items():
        spec = declared.get(connection_id)
        if spec is not None and not authorized_for(spec, user_context.scopes if user_context else None):
            # Checked before the grant is even read. A user who once held the scope may still have a
            # perfectly good stored credential; the point of the gate is that an administrator's
            # decision outranks it, and outranks it from the very next turn.
            logger.info(
                "Connection %s needs scope %r, which this identity does not hold — no tools this turn",
                connection_id,
                spec.required_scope,
            )
            continue
        if spec is None:
            # Normally caught by the extension's cross-check at build time, but this
            # function is independently callable — a missing catalog entry must be skipped like
            # any other broken connection, never crash the whole turn.
            logger.error("Connection %s has tools registered but was never declared via add(...)", connection_id)
            continue
        # Everything a third-party resolver or tool class can do lives inside this try —
        # `_credential_for` included, since it is that resolver's protocol methods. A bug in one
        # connection's resolver must not take down the tools of every *other* connection.
        try:
            credential = await _credential_for(
                spec, connection_id=connection_id, user_context=user_context, store=store
            )
            if credential is None:
                continue  # not connected: the helper already logged why
            instance = cls(credential)
            specs = [bind(tool, instance) for tool in describe_tools(cls, connection_id)]
        except Exception:
            logger.exception("Skipping connection %s — building its tools failed", connection_id)
            continue
        if specs:
            resolved.append(ConnectedTool(connection_id=connection_id, specs=specs))
    return resolved
