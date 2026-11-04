"""The connections framework's entire extension surface: two small ``Protocol``s.

A connection is a capability an app declares on the extension's catalog
(``connections().add(connection_id, resolver=...)``). The router (``router.py``) and the
per-turn tool builder (``tools.py`` — SDK-agnostic, shared by every adapter) never ask
"what kind of connection is this" — they only ever call
``CredentialResolver.resolve()`` and, if the resolver also implements ``Connectable``,
``begin_authorize``/``handle_callback``. A new provider (Slack, ...) or an entirely new credential
shape (a static API key, a service-account file, ...) is one new class implementing one or both
protocols — never an edit to the router, the tool builder, or the grant
store. Mirrors the existing ``AgentAdapter`` protocol (``rb2.core.adapter``) and the
``_FRAMEWORK_MODULES`` registry (``rb2.core.registration``): one seam, one implementation per
kind, registered by the app author, not hardcoded in core.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from rb2.db import Database

    from .store import ConnectionGrantStore


@dataclass
class ConnectionGrant:
    """One scope's stored credential for one connection — ``credential_data`` is opaque to
    everything except the resolver that wrote it (see ``store.py``)."""

    scope_key: str
    connection_id: str
    credential_data: dict[str, Any]
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def is_expired(self) -> bool:
        """Whether this grant's credential is at/past its expiry and must be refreshed before use.
        A ``None`` ``expires_at`` (a resolver kind with no expiry concept) is never expired."""
        return self.expires_at is not None and datetime.now(timezone.utc) >= self.expires_at


class GrantRefused(Exception):
    """A callback that completed but must not become a grant — carrying a reason for the user.

    Raised from ``Connectable.handle_callback`` when the provider answered successfully and the
    answer is still not something to store: the commonest case is a consent screen where the user
    unticked a scope, so the credential would be written, reported connected, and then fail every
    call it was granted for.

    An exception rather than a fourth ``handle_callback`` return value: the protocol's ``bool`` stays
    a bool, every existing resolver keeps satisfying it unchanged, and the router already renders
    structured failures into the popup. ``str(exc)`` is shown to the user, so write it for them.
    """


@runtime_checkable
class CredentialResolver(Protocol):
    """Turns a stored grant (or its absence) into a usable credential string.

    Implementations own the shape of ``credential_data`` and ``scope_key`` entirely — the router and
    the tool builder never inspect either, they just pass them through.
    """

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        """Which identity a grant belongs to for this resolver — ``user_id`` for a per-user
        resolver (e.g. Google Calendar: my calendar, my grant), ``tenant_id`` for a per-workspace one
        (e.g. a Slack bot token shared by everyone on that tenant). Resolvers with no real per-scope
        grant (a static key) can return either; it's never looked at."""
        ...

    async def resolve(
        self,
        grant: ConnectionGrant | None,
        *,
        store: ConnectionGrantStore,
        scope_key: str,
        connection_id: str,
    ) -> str | None:
        """A ready-to-use credential string, refreshing and persisting via ``store`` first if the
        grant needs it. ``None`` means not connected / not usable right now (revoked, expired with no
        refresh token, a static key that isn't configured) — callers must degrade gracefully, never
        raise."""
        ...


@runtime_checkable
class Connectable(Protocol):
    """Resolvers that need a user-facing consent round trip implement this too.

    ``isinstance(resolver, Connectable)`` is how the router decides whether an authorize/callback
    route — and a "Connect" button in the widget — exists for this connection at all. A resolver with
    no interactive step (a static API key) simply doesn't implement it.
    """

    async def begin_authorize(
        self,
        *,
        scope_key: str,
        connection_id: str,
        store: ConnectionGrantStore,
    ) -> tuple[str, str]:
        """Return ``(authorize_url, csrf_state)``. ``store`` is handed in so a resolver can look at
        any existing grant (e.g. to decide whether to force a fresh consent screen); persisting the
        CSRF state row itself (state/scope_key/connection_id/return_to) is the router's job — this
        method never sees ``return_to``, it has no bearing on the provider's URL. ``csrf_state`` must
        match :data:`~rb2.connections.store.STATE_SHAPE` (``secrets.token_urlsafe(32)`` does)."""
        ...

    async def handle_callback(
        self,
        *,
        code: str | None,
        error: str | None,
        scope_key: str,
        connection_id: str,
        store: ConnectionGrantStore,
    ) -> bool:
        """Exchange the code and persist the resulting grant via ``store`` itself — the
        ``credential_data`` shape is this resolver's own business. Returns whether it succeeded."""
        ...


@runtime_checkable
class Disconnectable(Protocol):
    """Resolvers whose grant stands for something *beside* the stored credential implement this too.

    ``DELETE /api/connections/{id}`` forgets the grant row itself — that half is the store's and is
    the same for every resolver. What the router cannot know is whether the grant meant anything
    else: a resolver whose "credential" is an identity link recorded elsewhere (a Slack account bound
    to the signed-in user, ADR 0186) has a second row to forget, and it is the only thing that knows
    where. Optional and ``isinstance``-checked like ``Connectable``. The router calls it *after* the
    grant is gone, whether or not a grant was actually there — a link can outlive its grant — and a
    failure here is logged, never turned into an error on a disconnect that has already happened.
    """

    async def on_disconnect(self, *, scope_key: str, connection_id: str, store: ConnectionGrantStore) -> None: ...


@runtime_checkable
class BundleConnectable(Protocol):
    """Connectable resolvers whose consent screens can be merged into **one** round trip.

    Three Google connections on one OAuth2 client are three consent screens for a user who wants
    all three — and the first thing that user asks for is a button that does it once. That is a
    property of the *provider*, not of the router: it exists only where several connections share
    one authorization server and one client, so that one ``code`` can be exchanged for one token
    covering every member's scopes. The protocol says which resolvers can be asked, and lets the
    resolver run the merged flow itself; the router only groups by :meth:`bundle_key` and forwards.

    Every member of a bundle answers the same ``bundle_key``, so any one of them can run the flow
    for all: the router calls :meth:`begin_bundle_authorize` and :meth:`handle_bundle_callback` on
    the first, passing the whole group as ``members`` (connection id → resolver). An
    implementation must refuse a member it cannot merge with — a different provider or client
    slipped in under the same key is a bug, not a degradation.

    A merged consent is stored as one grant **per member**, so afterwards each connection is
    exactly what a separate Connect would have produced: independently listed, independently
    disconnected. Partial approval (a provider that lets the user untick scopes) is a legitimate
    outcome, reported per member rather than refused wholesale — the members that were covered
    connect, the rest keep their own Connect button.
    """

    def bundle_key(self) -> str:
        """Which resolvers this one can share a consent screen with: equal keys, one screen."""
        ...

    async def begin_bundle_authorize(
        self,
        *,
        members: Mapping[str, BundleConnectable],
        scope_key: str,
        store: ConnectionGrantStore,
    ) -> tuple[str, str]:
        """``(authorize_url, csrf_state)`` for one consent covering every member's scopes."""
        ...

    async def handle_bundle_callback(
        self,
        *,
        code: str | None,
        error: str | None,
        members: Mapping[str, BundleConnectable],
        scope_key: str,
        store: ConnectionGrantStore,
    ) -> dict[str, bool]:
        """Exchange the one code, store a grant for every member the token covers, and say which
        did (connection id → granted). A declined or failed exchange is ``False`` for every member."""
        ...


@runtime_checkable
class Validatable(Protocol):
    """Resolvers that can detect their own misconfiguration (e.g. a missing client secret)
    implement this too, so ``RagbitsApp.fastapi()`` can fail at server boot instead of at the first
    user click. Optional — a resolver with nothing meaningful to check at boot time (e.g.
    ``StaticApiKeyResolver``, whose env var may legitimately be set *after* the server starts)
    simply doesn't implement it."""

    def validate(self) -> None:
        """Raise if this resolver is misconfigured. Called once, at build time."""
        ...


@runtime_checkable
class PassivePresence(Protocol):
    """A non-interactive resolver that can say whether its credential is *configured* without
    resolving it — no network, no refresh, no provider (ADR 0211): ``StaticApiKeyResolver`` reads
    whether its variable is set. What a console listing asks; a resolver without it is never called
    by a listing, and its presence reads as unknown."""

    def configured(self) -> bool:
        """Whether the credential is configured here, read from local configuration only."""
        ...


def connection_scope(connection_id: str) -> str:
    """The scope gating one declared connection (ADR 0143): ``connections:{id}``.

    Derived from the connection's own id rather than configured beside it: ADR 0074 chose an
    enumerable string over a predicate precisely so a console could offer the name, and two
    spellings of one name is how a console comes to offer a tick that gates nothing.

    Spelled here rather than imported from ``rb2.permissions``: this package must not depend on
    that one, and the shared vocabulary between them is :mod:`rb2.core.scopes`, which declares the
    id rule and deliberately not the namespaces.
    """
    return f"connections:{connection_id}"


@dataclass(frozen=True)
class SharedCredential:
    """One named shared credential a service account may be bound to (ADR 0211) — a project key an operator
    chooses by its ``label`` ("Hotelbeds · sandbox"), never by its value. Its ``resolver`` is shared
    and non-interactive: a static key the project configured, the same for every service account that picks it."""

    label: str
    resolver: CredentialResolver


@dataclass(frozen=True)
class ConnectionSpec:
    """A connection an app declares via the catalog's ``add(...)``.

    ``id`` is the stable key used in URLs and grant rows (e.g. ``"google-calendar"``); ``resolver``
    is what actually knows how to get (and, if applicable, obtain) a credential for it — see
    ``CredentialResolver``/``Connectable`` above.

    ``credential_only`` is the app saying "this connection hands a credential to code I wrote"
    (via ``connection_credential``) rather than unlocking tools this framework builds. It exists
    purely so the boot check can tell that apart from a connection nobody consumes at all — the
    two look identical from here, and the second is a Connect button that cannot do anything.

    ``required_scope`` is an administrator's gate in front of the user's own consent (ADR 0074, as
    amended by ADR 0143): the connection exists for everyone, but only a caller holding that scope
    may authorize it or have its tools built. ``None`` — the default — is the behaviour every
    connection had before: available to anyone signed in.

    It is **derived** from the connection's own id (:func:`connection_scope`) rather than spelled
    beside it, so the name the gate reads and the name the console offers cannot drift apart. ADR
    0074 named a *role* here, which made the connection's id double as a job title in the access
    panel; a scope is what it always was — the name of a gate in code, which an operator composes
    roles out of rather than types.

    It names a **scope**, never a group: a scope is resolved from what this project's own
    administrator granted (ADR 0103), a group is whatever the identity provider says, and only the
    first is safe to gate on (ADR 0073).

    ``prompt_to_connect`` decides what the model sees of this connection's tools while the user
    has not connected it yet (ADR 0176). On, the default, the turn still offers them as
    *placeholder tools*: same names and schemas, but calling one asks the user to connect instead
    of running. Off, they are absent until the user connects, as every connection was before.
    """

    id: str
    display_name: str
    resolver: CredentialResolver
    description: str | None = field(default=None)
    credential_only: bool = field(default=False)
    required_scope: str | None = field(default=None)
    prompt_to_connect: bool = field(default=True)
    #: The named shared credentials a service account chooses between (ADR 0211), by id; empty — the default —
    #: is one shared credential, ``resolver``, as before. A person's turn always uses ``resolver``.
    shared_credentials: Mapping[str, SharedCredential] = field(default_factory=dict)


class ConnectionCatalog(Protocol):
    """The whole of what an app's connection catalog owes the turn path (``tools.py``).

    Written down as a protocol because the catalog crosses a package boundary — every adapter's
    ``build_connection_tools`` forwards one, and an app can hand in its own object — so "anything
    with these three methods" is the real contract, not "a :class:`ConnectionsExtension`". Naming it
    also keeps that contract from growing by accident: the turn path may reach for these three
    methods and nothing else, which is what stopped the old back-injection of the whole ``RagbitsApp``.
    """

    def connections(self) -> dict[str, ConnectionSpec]:
        """Every declared connection, keyed by the id used in URLs, grant rows and tool names."""
        ...

    def connection_tool_classes(self) -> dict[str, type]:
        """The tool class registered for each connection that has one — connection id -> class."""
        ...

    def database(self) -> Database:
        """The app's database, for the grant store. Raises if the app lifespan has not started."""
        ...


# --- whose credential a connection holds (ADR 0202) ---------------------------------------------------

#: ``account`` — every account (a person, a service account) holds a grant of its own, under a key of its own;
#: ``shared`` — one credential serves many accounts: a tenant-wide grant, a static project key;
#: ``None`` — the resolver gives no key at all for an identified account, so nothing can be held.
CredentialScope = Literal["account", "shared"]


def credential_scope(resolver: CredentialResolver) -> CredentialScope | None:
    """Whether a connection's credential is held per account or shared — what decides how a service account can
    be given it (ADR 0202). ``None`` — no service account can hold it — unless that is known for certain.

    A resolver says so itself with a ``credential_scope`` attribute (``"account"``: its key for an
    account is that account's alone and the credential behind it is that grant; ``"shared"``: one
    credential serves many accounts). The shipped resolvers declare it — ``OAuth2Resolver`` from its
    ``scope_kind``, ``StaticApiKeyResolver`` shared, the Slack connection per account. A resolver that
    declares nothing is held by no service_account: its behaviour cannot prove that a key is one account's — a
    pool of service accounts keyed by a hash of the id looks per account to every probe — and
    guessing wrong hands a service account someone else's credential.
    """
    try:
        declared = getattr(resolver, "credential_scope", None)
    except Exception:
        return None
    return declared if declared in ("account", "shared") else None


def service_account_resolver(spec: ConnectionSpec, binding: Mapping[str, Any] | None) -> CredentialResolver | None:
    """The resolver a service account's turn uses for a shared connection it is bound to (ADR 0211): the named
    credential its binding chose where the connection declares several — ``None``, fail closed, for a
    binding that chose none or one no longer declared — and the connection's own resolver otherwise."""
    if binding is None:
        return None
    if not spec.shared_credentials:
        return spec.resolver
    chosen = spec.shared_credentials.get(str(binding.get("choice") or ""))
    return chosen.resolver if chosen is not None else None
