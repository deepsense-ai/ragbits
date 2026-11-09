r"""Optional per-user (or per-tenant) *connections* for the ragbits serving layer — a serve extension.

A connection is a capability an app declares, gating a class of tools behind whatever credential
the connection's resolver produces. Since the pivot the whole framework lives in
this distribution: the ``CredentialResolver``/``Connectable`` protocols (``base.py``), the built-in
OAuth2 and static-key resolvers, the grant store and its table schema, the ``/api/connections/*``
routes, and the SDK-neutral tool builder (``tools.py``) every adapter shares.

The app declares its catalog on the extension's config object; the extension is then the turn's
**capability provider** (ADR 0038) — every turn, it resolves the current user's grants into
:class:`rb2.core.tools.ToolSpec`\ s on ``TurnContext.capabilities``, and each adapter renders
them into its SDK's native tools with no wiring in the app::

    from rb2.connections import connections, OAuth2Resolver, GOOGLE

    conns = connections()
    conns.add("google-calendar", display_name="Google Calendar",
              resolver=OAuth2Resolver(provider=GOOGLE, scopes=[...]))

    @conns.tools("google-calendar")
    class GoogleCalendarTools:
        def __init__(self, access_token: str) -> None: ...
        async def create_calendar_event(self, summary: str, date: str) -> str: ...

    app.use(conns)                     # routes, schema, catalog, boot validation, the capability
    tools = await build_tools()        # a function-path agent renders this turn's set (per adapter package)

An app whose own client already knows how to call the provider (typically one ported from an earlier
framework) skips ``tools`` and reads the credential directly instead::

    conns.add("google-drive", display_name="Google Drive", resolver=..., credential_only=True)
    token = await connection_credential(conns, "google-drive", rb2.current_context())

``credential_only=True`` is what tells the boot check that connection *is* consumed; without it, a
connection with no tools is reported at startup as a Connect button that unlocks nothing.

Until the user connects, a connection's tools still reach the model as *placeholder tools*
(ADR 0176): same names and schemas, but a call emits ``connections.required`` into the turn, which
the chat renders as a Connect card, and tells the model to wait. ``add(..., prompt_to_connect=False)``
keeps them hidden instead.

Nothing is handed to an adapter by hand any more — neither ``connections=`` on a class adapter nor
a catalog argument in an agent function. The two methods the tool builder ever calls —
``connections()`` and ``connection_tool_classes()`` — live on this object, and the runtime is the
only caller.
"""

from __future__ import annotations

import asyncio
import logging
import re
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rb2.ext import (
    WEB_CHANNEL_ID,
    Capability,
    Data,
    Erasure,
    Extension,
    Server,
    ServerContext,
    Turn,
    WebSurface,
)
from rb2.ext.identity import valid_scope_id
from rb2.ext.tools import user_context_from

if TYPE_CHECKING:
    from rb2.db import Database
    from rb2.ext import TurnContext

from . import service_accounts
from .base import (
    BundleConnectable,
    Connectable,
    ConnectionCatalog,
    ConnectionGrant,
    ConnectionSpec,
    CredentialResolver,
    Disconnectable,
    GrantRefused,
    PassivePresence,
    SharedCredential,
    Validatable,
    connection_scope,
    credential_scope,
)
from .oauth2 import GOOGLE, NormalizedToken, OAuth2ProviderConfig, OAuth2Resolver
from .static_key import StaticApiKeyResolver
from .store import EXTENSION_ID, SCHEMA, ConnectionGrantStore, GrantRevoked, PendingAuthorization, erase_tenant
from .tools import (
    CONNECTION_REQUIRED_EVENT,
    ConnectedTool,
    ToolDescriptor,
    ToolSpec,
    UnsupportedAnnotation,
    announce_connection_required,
    authorized_for,
    connection_credential,
    describe_tools,
    placeholder_tools,
    resolve_connected_tools,
    validation_errors,
)

logger = logging.getLogger(__name__)

#: A named shared credential's id (ADR 0211): what a service account binding records, never a secret.
_CHOICE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")


#: How often the extension lifespan sweeps expired step-up CSRF state rows — an abandoned
#: authorize flow leaves a row behind, and its TTL only marks it expired; this deletes it.
_CLEANUP_INTERVAL_S = 3600


async def sweep_expired_states(db: Database) -> None:
    """One pass deleting expired step-up CSRF state rows — an abandoned authorize flow leaves a
    row behind, and its TTL only makes it unreadable, never deletes it.

    Connection *grants* are deliberately not swept: there, ``expires_at`` means "refresh this
    before use", not "this row is garbage". Factored out of the lifespan loop so a test can run a
    pass without waiting out its sleep."""
    await ConnectionGrantStore(db).cleanup_expired()


class _ConnectionsCapability:
    """The catalog's agent-space part: this turn's unlocked connection tools (tools only, no context)."""

    def __init__(self, catalog: ConnectionCatalog) -> None:
        self._catalog = catalog

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        # Placeholder tools (ADR 0176) only for a real person: under the no-auth escape hatch
        # every connections route answers 503, so a Connect card could only fail.
        prompting = ctx.principal is not None and not ctx.principal.anonymous
        resolved = await resolve_connected_tools(self._catalog, user_context_from(ctx), placeholders=prompting)
        return Capability(tools=[spec for connected in resolved for spec in connected.specs])


class Connections:
    """The app's connection catalog — an :class:`~rb2.ext.ExtensionSource` (ADR 0257): the app
    declares on it, hands it to ``app.configure([...])``, and the extension it produces resolves
    each turn's tools from it. The tool builder only ever calls :meth:`connections` and
    :meth:`connection_tool_classes`; the extension's state is this object, so a route or a channel
    reaches the catalog as ``ExtensionState("connections")`` / ``runtime.extension_state(...)``.
    """

    def __init__(self, *, result_page: str | None = None, workspace_entry: bool = True) -> None:
        self._specs: dict[str, ConnectionSpec] = {}
        self._tool_classes: dict[str, type] = {}
        #: The app's embedded database, captured by the extension lifespan — what
        #: :func:`resolve_connected_tools` reads through :meth:`database` on the turn path, where no
        #: request object is in scope.
        self._db: Any = None
        #: The app's own page for the consent popup (ADR 0224): the callback sends the popup there
        #: with a one-time result id, and the connecting step opens it first. ``None`` keeps the
        #: plain page.
        self.result_page = result_page
        #: The Connections workspace entry and its panel (ADR 0248). Off, the app offers the list
        #: itself and answers ``requestOpen('connections.panel')``; the connection card stays.
        self.workspace_entry = workspace_entry
        self._extension: Extension | None = None

    # --- the app-author surface (was RagbitsApp.add_connection / connection_tools) -------------

    def add(
        self,
        connection_id: str,
        *,
        display_name: str,
        resolver: CredentialResolver,
        description: str | None = None,
        credential_only: bool = False,
        restricted: bool = False,
        required_role: str | None = None,
        prompt_to_connect: bool = True,
        shared_credentials: Mapping[str, SharedCredential] | None = None,
    ) -> Connections:
        """Declare an optional capability a signed-in user (or their tenant) can opt into later
        from the widget.

        ``resolver`` is what actually knows how to get a credential for this connection — an
        :class:`OAuth2Resolver` for an interactive capability the user consents to (e.g.
        Google Calendar: that connection's scopes on the same identity, never a second login), a
        :class:`StaticApiKeyResolver` for a project-level secret with no per-user consent at all,
        or any other class implementing :class:`CredentialResolver`. Until a resolver reports a
        usable credential, the capability is simply absent.

        ``connection_id`` is a stable key (e.g. ``"google-calendar"``) used in URLs and grant
        rows. Attach the tools a connection unlocks with :meth:`tools`.

        Pass ``credential_only=True`` when the app reads the credential itself with
        :func:`connection_credential` instead of registering tools — otherwise :meth:`_configure`
        warns at boot that connecting this does nothing, which is the whole point of that check.

        ``restricted=True`` puts an administrator's decision in front of the user's own (ADR 0074,
        as amended by ADR 0143): the connection gates on the scope ``connections:{connection_id}``,
        and only a caller holding it may authorize the connection or have its tools built. Leave it
        off and the connection behaves as every connection did before — offered to anyone signed in.
        The scope is *derived* from the id rather than spelled beside it, so the name the gate reads
        and the name an operator grants cannot drift apart; hand :meth:`scopes` to
        ``rb2.permissions.register(app, scopes=...)`` and the scope is one a role can be built out
        of.

        ``prompt_to_connect`` (default on) keeps the connection's tools in front of the model while
        this user has not connected it yet, as *placeholder tools* (ADR 0176): calling one runs
        nothing, puts a ``connections.required`` event in the turn so the chat shows a Connect
        card, and tells the model the user has to connect first. It applies only where connecting
        would help: the user may use the connection (``restricted``) and its resolver runs a
        consent flow (``Connectable``). Pass ``False`` to keep the tools hidden until connected.

        ``shared_credentials`` names several shared credentials a *service_account* may be bound to — a
        production key and a sandbox one, ``{"production": SharedCredential("Hotelbeds · production
        key", StaticApiKeyResolver(env_var=...)), ...}`` — of which an operator picks one per service_account
        (ADR 0211). Only for a shared ``resolver``, and each must be a shared, non-interactive
        resolver itself; ``resolver`` still serves every person's turn, unchanged.

        ``required_role`` is the deprecated spelling ADR 0074 shipped. Any value is treated as
        ``restricted=True``: every use of it in practice named the connection's own id, which is
        exactly what the derived scope now is.
        """
        if required_role is not None:
            warnings.warn(
                "connections.add(required_role=...) is deprecated — pass restricted=True instead; "
                "the scope is derived from the connection id (ADR 0143).",
                DeprecationWarning,
                stacklevel=2,
            )
        if connection_id in self._specs:
            raise ValueError(f"connection {connection_id!r} is already declared")
        # Checked here, at the call that chose the id, rather than wherever the derived scope is
        # first used. The catalog would refuse a malformed one three frames deep in somebody else's
        # boot, naming a string this call site never typed — and an app that never wires
        # :meth:`scopes` into `register(...)` would not fail at all: it would gate forever on a
        # scope no role could ever contain.
        if not valid_scope_id(connection_scope(connection_id)):
            raise ValueError(
                f"connection id {connection_id!r} cannot name a scope: use lower-case letters, digits, '_', '-' and '.'"
            )
        named = dict(shared_credentials or {})
        if named:
            if credential_scope(resolver) != "shared":
                raise ValueError(f"connection {connection_id!r}: shared_credentials need a shared resolver")
            for choice, credential in named.items():
                if not isinstance(credential, SharedCredential) or not _CHOICE_ID.fullmatch(str(choice)):
                    raise ValueError(
                        f"connection {connection_id!r}: shared_credentials maps short ids (a-z, 0-9, '-', '_') "
                        "to SharedCredential(label, resolver)"
                    )
                if not credential.label.strip() or len(credential.label) > 80:
                    raise ValueError(
                        f"connection {connection_id!r}: credential {choice!r} needs a label of 1-80 characters"
                    )
                if credential_scope(credential.resolver) != "shared" or isinstance(credential.resolver, Connectable):
                    raise ValueError(
                        f"connection {connection_id!r}: credential {choice!r} must be shared and non-interactive"
                    )
        self._specs[connection_id] = ConnectionSpec(
            id=connection_id,
            display_name=display_name,
            description=description,
            resolver=resolver,
            credential_only=credential_only,
            required_scope=(connection_scope(connection_id) if restricted or required_role is not None else None),
            prompt_to_connect=prompt_to_connect,
            shared_credentials=named,
        )
        return self

    def tools(self, connection_id: str) -> Callable[[type], type]:
        """Register a class of tools gated behind a declared connection.

        The decorated class's ``__init__`` must accept exactly one positional argument — the
        credential its resolver produced; every public ``async def`` method becomes an agent tool
        once the current identity has a usable credential. The framework does the grant lookup,
        refresh, and tool assembly — SDK-agnostically, in ``tools.py``, so the same class runs on
        every served SDK. Validated at boot (``configure``), not at the first turn.
        """

        def register(cls: type) -> type:
            if connection_id in self._tool_classes:
                raise ValueError(f"connection tools already registered for {connection_id!r}")
            self._tool_classes[connection_id] = cls
            return cls

        return register

    # --- what the tool builder reads (the whole capability protocol) -------------------------

    def connections(self) -> dict[str, ConnectionSpec]:
        return dict(self._specs)

    def scopes(self) -> list[tuple[str, str]]:
        """Every scope a declared connection gates on, as ``(id, description)`` pairs.

        The names live in the ``add(...)`` calls and nowhere else; this is how an app hands them to
        the scope catalog, so that adding a gated connection does not also mean remembering to type
        its name into a second place::

            rb2.permissions.register(app, scopes=[*conns.scopes(), *procedures.scopes()])

        The description is the connection's own display name and blurb, because those are already
        the best available answer to "what does granting this give someone?" and an operator
        building a role should not be reading ids.

        Composed by the *app* rather than discovered by the permissions extension, deliberately:
        an extension reaching into another's catalog would be a dependency the packaging refuses,
        and one explicit line in the app is the smaller thing. The shared vocabulary that lets the
        two name the same scope without depending on each other is :mod:`rb2.core.scopes`.
        """
        return [
            (spec.required_scope, spec.description or f"Use the {spec.display_name} connection")
            for spec in sorted(self._specs.values(), key=lambda spec: spec.id)
            if spec.required_scope is not None
        ]

    def required_roles(self) -> list[str]:
        """Deprecated (ADR 0143): the gated connections' ids, which is what the old role names were.

        Kept one release so an app that still *calls* it keeps starting, and nothing more — there is
        nowhere to pass the result any more. The gate reads ``connections:google-drive``, so an id
        from here would gate nothing even if it could still be handed over. Use :meth:`scopes` with
        ``rb2.permissions.register(app, scopes=...)``.
        """
        warnings.warn(
            "Connections.required_roles() is deprecated — use scopes() with "
            "rb2.permissions.register(app, scopes=...) (ADR 0143).",
            DeprecationWarning,
            stacklevel=2,
        )
        return sorted(spec.id for spec in self._specs.values() if spec.required_scope is not None)

    def connection_tool_classes(self) -> dict[str, type]:
        return dict(self._tool_classes)

    # --- what a service account holds (ADR 0202) — reached by a channel through the extension set ------

    async def service_account_connections(
        self,
        db: Database,
        *,
        tenant_id: str,
        account_id: str,
        scopes: Collection[str] | None,
        exclude: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        """Every connection a service account could hold, as it holds it now
        (:func:`service_accounts.connections_of`)."""
        listed = await service_accounts.connections_of(
            self._specs, db, tenant_id=tenant_id, account_id=account_id, scopes=scopes, exclude=exclude
        )
        return [entry.as_dict() for entry in listed]

    async def bind_service_account(
        self,
        db: Database,
        *,
        tenant_id: str,
        account_id: str,
        connection_id: str,
        scopes: Collection[str] | None,
        by: str,
        admitted: Callable[[], Awaitable[bool]],
        credential: str | None = None,
    ) -> dict[str, Any]:
        """Bind a connection to a service account (:func:`service_accounts.bind`); refusals are ``ValueError``s.
        ``admitted`` re-reads whether the service account is enabled, after the binding's generations are read.
        ``credential`` picks one of the connection's named shared credentials (ADR 0211)."""
        return await service_accounts.bind(
            self._specs,
            db,
            tenant_id=tenant_id,
            account_id=account_id,
            connection_id=connection_id,
            scopes=scopes,
            by=by,
            admitted=admitted,
            credential=credential,
        )

    async def unbind_service_account(
        self, db: Database, *, tenant_id: str, account_id: str, connection_id: str, by: str | None = None
    ) -> bool:
        """Take a connection from a service account (:func:`service_accounts.unbind`), recorded as ``by``'s."""
        return await service_accounts.unbind(
            self._specs, db, tenant_id=tenant_id, account_id=account_id, connection_id=connection_id, by=by
        )

    async def cancel_service_account_consent(
        self, db: Database, *, tenant_id: str, account_id: str, connection_id: str, by: str | None = None
    ) -> bool:
        """Drop a service account's pending consent for a connection, fenced
        (:func:`service_accounts.cancel_consent`)."""
        return await service_accounts.cancel_consent(
            self._specs, db, tenant_id=tenant_id, account_id=account_id, connection_id=connection_id, by=by
        )

    async def suspend_service_account(self, db: Database, *, tenant_id: str, account_id: str) -> None:
        """A service account was disabled (:func:`service_accounts.suspend`)."""
        await service_accounts.suspend(self._specs, db, tenant_id=tenant_id, account_id=account_id)

    def database(self) -> Database:
        """The app's :class:`rb2.db.Database`, available once the app lifespan has started —
        how the tool builder reaches the grant store from a turn (no request in scope there)."""
        if self._db is None:
            raise RuntimeError(
                "the connections catalog has no database yet — it is captured from the server's database "
                "when the app lifespan starts; app.use(connections()) it into a running app"
            )
        return self._db

    # --- extension wiring --------------------------------------------------------------------

    def as_extension(self) -> Extension:
        """The extension this catalog produces — built once; its parts read the catalog live, so a
        connection added after ``configure`` is still served."""
        if self._extension is None:
            from .router import router

            self._extension = Extension(
                EXTENSION_ID,
                data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)),
                turn=Turn(capability=_ConnectionsCapability(self)),
                server=Server(
                    routers=[router], config=self._config, configure=self._configure, lifespan=self._lifespan
                ),
                surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
            )
        return self._extension

    def __getattr__(self, name: str) -> Any:
        # Reading a part (``conns.lifespan``, ``conns.routers``) falls through to the extension.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.as_extension(), name)

    def _configure(self, app: Any) -> None:
        """Boot-time validation (was ``RagbitsApp.fastapi()``): a broken tool class or resolver
        fails the server start, naming every problem at once, instead of surfacing mid-turn."""
        _check_result_page(self.result_page)
        unknown = set(self._tool_classes) - set(self._specs)
        if unknown:
            raise ValueError(
                f"connection tools registered for undeclared connection(s): {sorted(unknown)} — call add(...) first"
            )
        if problems := validation_errors(self._tool_classes):
            raise ValueError("invalid connection tools:\n  - " + "\n  - ".join(problems))
        for connection_id, spec in self._specs.items():
            if isinstance(spec.resolver, Validatable):
                try:
                    spec.resolver.validate()
                except Exception as exc:
                    raise ValueError(f"connection {connection_id!r} failed validation: {exc}") from exc
            self._warn_if_nothing_consumes(spec)

    def _warn_if_nothing_consumes(self, spec: ConnectionSpec) -> None:
        """Name a connection whose Connect button cannot do anything.

        Declaring a connection and never registering tools for it is legal — an app may read the
        credential itself with :func:`connection_credential` — but the two cases are
        indistinguishable from here, and the second is a silent no-op of the worst kind: the user
        completes a real consent screen, the panel says "connected", and the agent gains nothing.
        Every visible signal reports success, which is why ``credential_only`` has to be *said*
        rather than inferred.

        A warning, not an error, and once at boot (mirroring ``tools._warn_about_skipped``): an app
        mid-development may legitimately declare a connection before wiring its tools.
        """
        if spec.credential_only or spec.id in self._tool_classes:
            return
        logger.warning(
            "connection %r is declared but nothing consumes it: no tool class is registered and it is "
            "not marked credential_only. Connecting it will complete an OAuth flow and unlock nothing. "
            "Register tools with conns.tools(%r)(YourTools), or pass credential_only=True if the app "
            "reads the credential itself via connection_credential().",
            spec.id,
            spec.id,
        )

    def _config(self) -> dict:
        """The catalog (id/name/description, no per-user status) as this extension's public
        feature payload — what the web channel mirrors to ``/api/config``'s ``connections``
        key and any other channel reads in-process (ADR 0020)."""
        return {
            "available": [
                {"id": spec.id, "display_name": spec.display_name, "description": spec.description}
                for spec in self._specs.values()
            ],
            "workspace_entry": self.workspace_entry,
        }

    @asynccontextmanager
    async def _lifespan(self, ctx: ServerContext) -> AsyncIterator[Connections]:
        # The catalog itself is the extension's state — what the routes and a channel read; the
        # database handle the turn-path tool builder reads back off this object; the sweep keeps
        # abandoned authorize flows from accumulating expired CSRF state rows.
        self._db = ctx.db

        async def sweep() -> None:
            # The first sweep runs immediately, not an interval in: a server that restarts more
            # often than the interval would otherwise never sweep at all.
            while True:
                try:
                    await sweep_expired_states(ctx.db)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("connections cleanup (expired states and popup results) failed")
                await asyncio.sleep(_CLEANUP_INTERVAL_S)

        task = asyncio.create_task(sweep())
        try:
            yield self
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def connections(*, result_page: str | None = None, workspace_entry: bool = True) -> Connections:
    """An empty connection catalog — declare on it, then hand it to ``app.configure([...])``.

    ``result_page`` is a path on this server, such as ``"/connections/result"``, where the app
    renders the consent popup itself (ADR 0224). It must be a plain path: the popup is sent there
    after a provider redirect, so anything that could point elsewhere is refused at declaration.

    ``workspace_entry=False`` drops the Connections entry, its panel, ``?open=connections`` and the
    answer to ``requestOpen('connections.panel')``, for an app that offers the list itself; the
    connection card stays (ADR 0248).
    """
    _check_result_page(result_page)
    return Connections(result_page=result_page, workspace_entry=bool(workspace_entry))


#: The name the catalog had while it subclassed ``Extension`` (before ADR 0257).
ConnectionsExtension = Connections


def _check_result_page(path: str | None) -> None:
    """A result page is a plain path on this server: one leading ``/`` (so no scheme and no host),
    nothing after it, and no backslash a browser might read as a slash."""
    if path is not None and (not path.startswith("/") or path.startswith("//") or any(c in path for c in "?#\\")):
        raise ValueError(f"result_page must be a plain path on this server, such as '/connections/result': {path!r}")


def extension() -> Connections:
    """The zero-config entry point: installed with no declared connections, the routes exist and
    answer with an empty catalog; a configured ``connections()`` overrides this by id."""
    return connections()


__all__ = [
    "GOOGLE",
    "BundleConnectable",
    "Connectable",
    "ConnectedTool",
    "ConnectionCatalog",
    "ConnectionGrant",
    "ConnectionGrantStore",
    "ConnectionSpec",
    "Connections",
    "ConnectionsExtension",
    "CredentialResolver",
    "Disconnectable",
    "GrantRefused",
    "NormalizedToken",
    "OAuth2ProviderConfig",
    "OAuth2Resolver",
    "GrantRevoked",
    "PassivePresence",
    "PendingAuthorization",
    "SharedCredential",
    "StaticApiKeyResolver",
    "ToolDescriptor",
    "ToolSpec",
    "UnsupportedAnnotation",
    "Validatable",
    "CONNECTION_REQUIRED_EVENT",
    "announce_connection_required",
    "authorized_for",
    "connection_scope",
    "connection_credential",
    "connections",
    "describe_tools",
    "extension",
    "placeholder_tools",
    "resolve_connected_tools",
    "validation_errors",
]
