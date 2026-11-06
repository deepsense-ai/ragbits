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

import dataclasses
import functools
import logging
import types
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rb2.core.context import current_context
from rb2.core.tools import (
    ToolDescriptor,
    ToolSpec,
    UnsupportedAnnotation,
    bind,
    describe_tools,
    guarded,
    validation_errors,
)
from rb2.core.turn_events import emit_event
from rb2.web.surface import WEB_CHANNEL_ID

from .base import Connectable, ConnectionCatalog, ConnectionSpec, credential_scope, service_account_resolver
from .store import ConnectionGrantStore

if TYPE_CHECKING:
    from rb2.core.registration import UserContext

logger = logging.getLogger(__name__)

__all__ = [
    "CONNECTION_REQUIRED_EVENT",
    "ConnectedTool",
    "authorized_for",
    "ToolDescriptor",
    "ToolSpec",
    "UnsupportedAnnotation",
    "announce_connection_required",
    "connection_credential",
    "describe_connection_tools",
    "describe_tools",
    "placeholder_tools",
    "resolve_connected_tools",
    "validation_errors",
]


#: The CUSTOM event a placeholder tool puts in the turn (ADR 0176): the user has to connect a
#: connection before the model can use it. Its ``value`` is ``{connection_id, display_name,
#: tool_name}``; the web channel renders it as a Connect card, another channel ignores it.
CONNECTION_REQUIRED_EVENT = "connections.required"


@dataclass(frozen=True)
class ConnectedTool:
    """Every tool one connection contributes for this turn.

    ``connected`` is ``False`` for a connection the user has not connected yet: its ``specs`` are
    then placeholder tools (:func:`placeholder_tools`), not authenticated ones.
    """

    connection_id: str
    specs: list[ToolSpec]
    connected: bool = True


#: What a placeholder's signature is read through: a bound method needs *an* instance, and the
#: real one cannot exist without a credential. Nothing on it is ever called.
_NO_INSTANCE = object()


def placeholder_tools(cls: type, spec: ConnectionSpec, *, prompted: set[str] | None = None) -> list[ToolSpec]:
    """``cls``'s tools for a connection the user has not connected yet: placeholder tools (ADR 0176).

    Each has the real tool's name, description and JSON Schema, and a handler the Pydantic AI and
    OpenAI edges infer the same schema from: it wraps the method bound to a stand-in, so
    ``inspect.signature`` reports the real parameters without ``self``, which is what :func:`bind`
    hands those edges for a connected tool. Nothing of ``cls`` runs, and no credential is involved.

    Calling one asks the user to connect (:func:`announce_connection_required`) and answers the
    model with what that returns. ``prompted`` is the turn's record of the
    connections already announced, so a model calling three tools of one connection shows one card;
    leave it ``None`` and every call announces.
    """
    announced = prompted if prompted is not None else set()
    return [_placeholder(tool, cls, spec, announced) for tool in describe_connection_tools(cls, spec)]


def describe_connection_tools(cls: type, spec: ConnectionSpec) -> list[ToolDescriptor]:
    """``cls``'s tools for connection ``spec`` (:func:`describe_tools` under its id), annotated for it.

    Their tool annotations (ADR 0241) default ``group`` to the connection's display name rather than
    its id — a method that claims no group, or claims the id, is listed under "Google Calendar", not
    ``google_calendar`` — and ``scope`` to the connection's ``required_scope``, the gate an
    administrator put in front of it. Whatever the method claimed itself wins.
    """
    described = describe_tools(cls, spec.id)
    return [
        dataclasses.replace(
            tool,
            annotations=dataclasses.replace(
                tool.annotations,
                group=spec.display_name if tool.annotations.group in (None, spec.id) else tool.annotations.group,
            ).defaulted(scope=spec.required_scope),
        )
        for tool in described
    ]


def announce_connection_required(
    connection_id: str,
    display_name: str,
    tool_name: str,
    *,
    prompted: set[str] | None = None,
    connect_card: bool | None = None,
) -> str | None:
    """Ask the person to connect ``connection_id``, which ``tool_name`` needed (ADR 0176, ADR 0229).

    Puts :data:`CONNECTION_REQUIRED_EVENT` in the running turn, once per connection: ``prompted`` is
    the turn's record of the connections already announced, updated here (``None``: every call
    announces). A placeholder tool calls this; so may an app whose own tool finds the connection
    missing.

    Args:
        connection_id: The connection's id in the catalog.
        display_name: Its name as the person knows it.
        tool_name: The call that needed it.
        prompted: The connections this turn already announced.
        connect_card: Whether the turn's surface shows the event as a card with a Connect button.
            ``None`` reads it off the turn: the web channel's does; another channel (Slack) says in
            its own words what to do, or nothing.

    Returns:
        What the call answers the model: the person is being asked, so it says so in a sentence at
        most and waits for them. ``None`` outside a served turn, where there is nobody to show the
        event to; the caller then says where to connect itself.
    """
    if prompted is None or connection_id not in prompted:
        value = {"connection_id": connection_id, "display_name": display_name, "tool_name": tool_name}
        if not emit_event(CONNECTION_REQUIRED_EVENT, value):
            return None
        if prompted is not None:
            prompted.add(connection_id)
    if connect_card is None:
        context = current_context()
        connect_card = context is not None and context.channel_id == WEB_CHANNEL_ID
    shown = (
        f"The user is shown a Connect button for {display_name} with your reply: do not tell them how to "
        f"connect it. Say in one short sentence at most what needs {display_name}, or nothing."
        if connect_card
        else f"Tell the user in one short sentence that this needs {display_name}, without explaining how to "
        "connect it: the conversation shows that itself where it can."
    )
    return (
        f"{display_name} is not connected for this user, so {tool_name} did not run. {shown} Do not call "
        f"{tool_name} again or work around it until the user says {display_name} is connected; then call it again."
    )


def _placeholder(tool: ToolDescriptor, cls: type, spec: ConnectionSpec, prompted: set[str]) -> ToolSpec:
    shape = types.MethodType(getattr(cls, tool.method_name), _NO_INSTANCE)

    async def ask_to_connect(*_args: Any, **_kwargs: Any) -> str:
        reply = announce_connection_required(spec.id, spec.display_name, tool.name, prompted=prompted)
        return reply or (
            f"{spec.display_name} is not connected for this user, so {tool.name} did not run. Tell them to "
            f"connect {spec.display_name} in the Connections settings, then call the tool again."
        )

    functools.update_wrapper(ask_to_connect, shape)
    return ToolSpec(
        name=tool.name,
        method_name=tool.method_name,
        description=tool.description,
        parameters=tool.parameters,
        output_schema=tool.output_schema,
        annotations=tool.annotations,
        handler=guarded(ask_to_connect, tool_name=tool.name),
        raw_handler=ask_to_connect,
    )


def _promptable(spec: ConnectionSpec, user_context: UserContext) -> bool:
    """Whether asking this user to connect ``spec`` could help: they are identified (a grant needs
    a key), the app did not opt out, and the resolver runs a consent flow. A static key that is
    missing is the operator's to fix, and a Connect card would offer the user nothing. Nor can a
    service_account connect anything — nobody signs in as it; its connections are bound by an operator
    (ADR 0198) — so a service account's turn simply has no tool for a connection it lacks."""
    if not spec.prompt_to_connect or not isinstance(spec.resolver, Connectable):
        return False
    if getattr(user_context, "principal_kind", "person") != "person":
        return False
    return bool(spec.resolver.scope_key_for(user_id=user_context.user_id or "", tenant_id=user_context.tenant_id))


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

    **A service account's turn holds only what was bound to it** (ADR 0202). A per-account credential is the
    service account's own grant, under its own key, so another service account's or a person's is never in reach. A
    shared credential — a tenant-wide grant, a static key — would be in reach of every service account of the
    tenant through the same key, so a service account gets it only where an operator bound it, deliberately, in
    a row of the service account's own (``service_account_bindings``); unbinding takes that row and never
    the credential.
    A resolver that gives no key for an account serves no service_account.
    """
    resolver = spec.resolver
    if getattr(user_context, "principal_kind", "person") == "service_account":
        scope = credential_scope(spec.resolver)
        if scope is None:
            return None
        if scope == "shared":
            binding = await store.shared_binding(user_context.user_id or "", connection_id)
            if not binding:
                logger.info(
                    "Connection %s holds a shared credential no operator bound to this service account", connection_id
                )
                return None
            # The named credential the binding chose (ADR 0211); a choice no longer declared is none.
            chosen = service_account_resolver(spec, binding)
            if chosen is None:
                logger.warning(
                    "Connection %s: this service account's chosen credential is no longer declared", connection_id
                )
                return None
            resolver = chosen
    scope_key = resolver.scope_key_for(user_id=user_context.user_id or "", tenant_id=user_context.tenant_id)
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
    grant = await store.get_grant(scope_key, connection_id) if isinstance(resolver, Connectable) else None
    credential = await resolver.resolve(grant, store=store, scope_key=scope_key, connection_id=connection_id)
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
        store = ConnectionGrantStore(catalog.database(), tenant_id=user_context.tenant_id, refresh_only=True)
        return await _credential_for(spec, connection_id=connection_id, user_context=user_context, store=store)
    except Exception:
        logger.exception("Resolving the credential for connection %s failed", connection_id)
        return None


async def _service_account_fence(
    store: ConnectionGrantStore, service_account: str, spec: ConnectionSpec, connection_id: str
) -> list | None:
    """The generations a service account's observation of ``connection_id`` is fenced on (ADR 0210), read
    before its credential is resolved: the service account's own, the credential's, and for a shared one the
    service account's binding of it — ``None`` for a connection no service account holds."""
    scope = credential_scope(spec.resolver)
    if scope not in ("account", "shared"):
        return None
    key = spec.resolver.scope_key_for(user_id=service_account, tenant_id=store.tenant_id)
    if not key:
        return None
    keys = [store.service_account_fence_key(service_account), (key, connection_id)]
    if scope == "shared":
        keys.append(store.binding_fence_key(service_account, connection_id))
    grants = [(key, connection_id)] if isinstance(spec.resolver, Connectable) else []
    return await store.generations(keys, grants=grants)


async def _observe(  # noqa: PLR0913 — one observation, field by field
    store: ConnectionGrantStore,
    service_account: str,
    connection_id: str,
    fence: list,
    *,
    kind: str,
    outcome: str,
    error: str | None,
) -> None:
    try:
        await store.observe_service_account_result(
            service_account, connection_id, kind=kind, outcome=outcome, error=error, fence=fence
        )
    except Exception:
        logger.warning(
            "Connection %s: recording what a service account's turn observed failed", connection_id, exc_info=True
        )


async def _observe_credential(  # noqa: PLR0913 — one observation, field by field
    store: ConnectionGrantStore,
    service_account: str,
    spec: ConnectionSpec,
    connection_id: str,
    fence: list,
    *,
    resolved: bool,
) -> None:
    """Whether a service account's *bound* connection's credential resolved this turn — an unbound one is no
    observation of a credential at all, and records nothing."""
    try:
        scope = credential_scope(spec.resolver)
        if scope == "shared":
            bound = await store.shared_binding(service_account, connection_id) is not None
        else:
            key = spec.resolver.scope_key_for(user_id=service_account, tenant_id=store.tenant_id)
            bound = isinstance(spec.resolver, Connectable) and await store.get_grant(key, connection_id) is not None
    except Exception:
        logger.warning("Connection %s: could not tell whether a service account holds it", connection_id, exc_info=True)
        return
    if bound:
        outcome = "resolved" if resolved else "unresolved"
        await _observe(store, service_account, connection_id, fence, kind="credential", outcome=outcome, error=None)


def _observed(
    spec: ToolSpec, store: ConnectionGrantStore, service_account: str, connection_id: str, fence: list
) -> ToolSpec:
    """``spec`` with its calls observed for a service account (ADR 0210): an answer records ``answered``, a raise
    its exception's type — never its message, which may carry what the provider said. Neither is the
    provider's health. Both forms are rebuilt from one observed method, so the guarded one still turns
    a failure into a tool result."""
    raw = spec.raw_handler or spec.handler

    @functools.wraps(raw)
    async def observed(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await raw(*args, **kwargs)
        except Exception as exc:
            await _observe(
                store, service_account, connection_id, fence, kind="call", outcome="raised", error=type(exc).__name__
            )
            raise
        await _observe(store, service_account, connection_id, fence, kind="call", outcome="answered", error=None)
        return result

    return dataclasses.replace(spec, handler=guarded(observed, tool_name=spec.name), raw_handler=observed)


async def resolve_connected_tools(
    catalog: ConnectionCatalog | None, user_context: UserContext | None, *, placeholders: bool = False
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

    ``placeholders=True`` (the capability's turn path, ADR 0176) also returns, for each connection
    this identity may use but has not connected, its tools as :func:`placeholder_tools`, marked
    ``connected=False``, when the connection prompts to connect and runs a consent flow. A
    connection the identity is not authorized for stays absent either way.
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
    # Refresh-only: a refresh may rotate a token, never write back one revoked while it ran (ADR 0202).
    store = ConnectionGrantStore(catalog.database(), tenant_id=user_context.tenant_id, refresh_only=True)
    prompted: set[str] = set()  # this turn's announced connections: one card per connection
    # A service account's turn records what it observed through each connection (ADR 0210): the console's only
    # evidence of a provider's health, never asked for by a listing.
    service_account = (
        user_context.user_id if getattr(user_context, "principal_kind", "person") == "service_account" else None
    )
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
            fence = (
                await _service_account_fence(store, service_account, spec, connection_id) if service_account else None
            )
            credential = await _credential_for(
                spec, connection_id=connection_id, user_context=user_context, store=store
            )
            if service_account and fence is not None:
                await _observe_credential(
                    store, service_account, spec, connection_id, fence, resolved=credential is not None
                )
            if credential is None:
                # Not connected: the helper already logged why.
                if placeholders and _promptable(spec, user_context):
                    resolved.append(
                        ConnectedTool(
                            connection_id=connection_id,
                            specs=placeholder_tools(cls, spec, prompted=prompted),
                            connected=False,
                        )
                    )
                continue
            instance = cls(credential)
            specs = [bind(tool, instance) for tool in describe_connection_tools(cls, spec)]
            if service_account and fence is not None:
                specs = [_observed(spec_, store, service_account, connection_id, fence) for spec_ in specs]
        except Exception:
            logger.exception("Skipping connection %s — building its tools failed", connection_id)
            continue
        if specs:
            resolved.append(ConnectedTool(connection_id=connection_id, specs=specs))
    return resolved
