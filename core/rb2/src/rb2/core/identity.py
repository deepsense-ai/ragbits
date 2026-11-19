"""The identity seam: who a request is *for*, resolved without core knowing how.

Core needs two things from whatever authenticates a deployment, and historically got both by
importing ``rb2.auth`` directly — which is why six extension distributions ended up depending on
a Google OAuth2 package none of them use (ADR 0039):

- **a principal** — who is calling, and which tenant they read and write under
  (:class:`~rb2.core.principal.Principal`);
- **a directory** — who *other* people are, so a share can name them (:class:`UserDirectory`).

Both arrive from an installed extension through ``Extension.identity`` (see
:mod:`rb2.core.extension`), a **core-space** part in ADR 0020's taxonomy: it serves
``/api/conversations``, ``/blobs`` and shares — ``rb2.serve`` routes over the runtime, not any one
channel's — which is exactly what that ADR meant by calling ``rb2-auth`` the HTTP API's principal
producer. With no such extension installed there is no way to authenticate anyone, and every
protected route 401s — unless the operator explicitly turned that off, which is
:class:`NoAuthProvider` and nothing else.

This module is framework-free, as everything under ``rb2.core`` is: the FastAPI dependency that
walks the chain lives one layer up, in :func:`rb2.serve.identity.get_principal`. ``Request``
appears here only in a type annotation, under ``TYPE_CHECKING``, the same way
:attr:`Extension.routers` names ``APIRouter``.

Note the deliberate neighbour: :mod:`rb2.serve.launcher` answers who a call is *from* (the
launcher proving itself to a project it started). Same word, different question, no shared
machinery — see that module's docstring.

## Why the outcome is three-valued

``get_principal`` is a precedence chain: an embed bearer token is checked before a session cookie,
which is checked before the no-auth default. The property that makes the chain safe is that a
credential which is *presented and invalid* stops it dead:

    A bearer token that fails verification, or a cookie that fails session validation, 401s
    immediately rather than falling through to the next mechanism or the dev escape hatch — a
    presented-but-invalid credential is a signal worth surfacing, not silently ignoring.

A provider returning ``Principal | None`` cannot express that. ``None`` would collapse "no
credential of my kind is here" together with "a credential is here and it is forged", and the
obvious ``for provider in providers`` loop would then fall a **rejected** credential through to the
next provider — or, worse, to :class:`NoAuthProvider`. That is an authentication bypass, and it is
the specific bug this three-valued result exists to make unwriteable. ``tests/test_serve_auth.py``
pins it: a forged bearer token 401s even with the no-auth escape hatch installed.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from rb2.config import base_url, base_url_is_insecure, default_tenant, default_user, load_env

from .principal import SERVICE_ACCOUNT, Principal, Speaker

#: How a service account came to exist (ADR 0223). Unknown is an answer, not a default to be fixed:
#: it is what every account from before the field reads, and only a reliable record may change it.
ORIGIN_AUTOMATIC = "automatic"
ORIGIN_MANUAL = "manual"
ORIGIN_UNKNOWN = "unknown"
ACCOUNT_ORIGINS = (ORIGIN_AUTOMATIC, ORIGIN_MANUAL, ORIGIN_UNKNOWN)

if TYPE_CHECKING:
    from fastapi import Request

    from rb2.db import Database

__all__ = [
    "Absent",
    "DirectoryUser",
    "IdentityContribution",
    "IdentityOutcome",
    "IdentityProvider",
    "LinkRefused",
    "LinkedIdentities",
    "NoAuthProvider",
    "SERVICE_ACCOUNT_KEY_PREFIX",
    "ServiceAccount",
    "ServiceAccountKey",
    "ServiceAccountKeys",
    "ServiceAccounts",
    "AccountInventory",
    "AccountRecord",
    "ACCOUNT_ORIGINS",
    "ORIGIN_AUTOMATIC",
    "ORIGIN_MANUAL",
    "ORIGIN_UNKNOWN",
    "account_inventory",
    "LocationCreated",
    "LocationCreation",
    "Principal",
    "Rejected",
    "Resolved",
    "Speaker",
    "UserDirectory",
    "dev_principal",
    "linked_identities",
    "no_auth_enabled",
    "no_auth_installed",
    "resolve_linked_identity",
    "sign_in_description",
    "user_directory",
]


# --- the user directory ---------------------------------------------------------------------


@dataclass(frozen=True)
class DirectoryUser:
    """A user resolved from the durable user directory — e.g. by email, to invite them to a shared
    conversation. Distinct from an authenticating provider's own user record: it holds only what
    the directory persists, and only what the caller needs in order to grant access — who they are
    and which tenant they belong to. ``tenant_key`` is ``None`` for a user who signed in before the
    column existed and hasn't signed in since. ``email_verified`` is ``True`` for any user
    :meth:`UserDirectory.get_user_by_email` returns, which only ever resolves a verified address.
    """

    user_id: str
    email: str | None
    name: str | None
    tenant_key: str | None
    email_verified: bool = False


class UserDirectory(Protocol):
    """The durable who's-who core reads in order to render a share.

    **Not an auth surface.** It answers "which user is this address" and "what are these users
    called"; it never answers "is this caller who they say they are".

    Two methods because those are the two questions core asks. The object satisfying it is the
    contributing extension's own store, which has a dozen other methods — this names what core may
    *call*, not what it is handed, and no adapter stands in between (one that forwarded two calls
    verbatim would earn nothing). The narrowing is the contract; keeping to it is core's job.
    """

    async def get_user_by_email(self, email: str) -> DirectoryUser | None: ...

    async def get_users_by_ids(self, user_ids: list[str]) -> dict[str, DirectoryUser]: ...


# --- what a provider may answer ------------------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    """This provider recognized the credential on the request and it checked out."""

    principal: Principal


@dataclass(frozen=True)
class Absent:
    """No credential of this provider's kind is on the request. Try the next provider."""


@dataclass(frozen=True)
class Rejected:
    """A credential of this provider's kind **was** presented and failed.

    Ends the chain immediately — see the module docstring. ``status_code`` is settable because not
    every rejection is a 401: a recognized, validly-signed session belonging to a disabled user is
    a 403, and saying so is more useful than pretending the credential was unreadable.
    """

    detail: str
    status_code: int = 401


IdentityOutcome = Resolved | Absent | Rejected


class IdentityProvider(Protocol):
    """One mechanism for recognizing a caller — a session cookie, a bearer token, a signed header.

    Stateless and request-scoped: providers are built once at app build and must read whatever
    they need (config, the database) off ``request.app.state`` per call, exactly as the routes do.
    """

    async def resolve(self, request: Request) -> IdentityOutcome: ...


# --- a linked identity, resolved with no request in hand -----------------------------------------


class LinkRefused(Exception):
    """A link the identity contributor will not record — carrying a reason for the person who asked.

    Raised from :meth:`LinkedIdentities.link` when the account is unknown, disabled or in another
    tenant, when the subject already proves a *different* account, or when the asserted address is
    not one the account holds (the contributor's own rule). ``str(exc)`` is shown to the user by
    whatever surface ran the link — write it for them, and never quote a secret in it.
    """


class LinkedIdentities(Protocol):
    """The identity seam's request-free half: who a *linked identity* is, and recording one (ADR 0186).

    A channel with no HTTP request from the person — a Slack message, a webhook — still holds a
    credential of a kind: the transport's signed statement that ``(provider, subject)`` said
    something. Whether that subject is an account this project admits is the identity contributor's
    question, asked here without a ``Request``; the channel vouches for nothing (ADR 0034). The
    outcome is the same three-valued one as :meth:`IdentityProvider.resolve`, for the same reason:
    ``Absent`` (no such link — offer to connect), ``Rejected`` (a link to an account this project no
    longer admits — a disabled user is a 403 here exactly as on the HTTP chain), ``Resolved`` (the
    principal, tenant and roles included).

    ``link`` records a subject against an account the caller has *already* authenticated by other
    means — a signed-in browser completing a connection's consent round trip, typically. The
    contributor owns the rule for what it will record; a refusal is :class:`LinkRefused` with a
    reason. ``unlink`` forgets every subject of ``provider`` that proves ``user_id`` and returns how
    many it forgot.
    """

    async def principal_for(self, provider: str, subject: str) -> IdentityOutcome: ...

    async def link(
        self,
        *,
        user_id: str,
        tenant_key: str,
        provider: str,
        subject: str,
        email: str | None,
        email_verified: bool,
    ) -> None: ...

    async def unlink(self, *, user_id: str, provider: str) -> int: ...


@dataclass(frozen=True)
class ServiceAccount:
    """A named account that is not a person (ADR 0220), as the identity contributor keeps it. Every
    location assigned to it executes as it, so its ``roles``, grants, connections, memory and
    conversations are shared by all of them. ``name`` is unique within ``tenant_key``, the one trusted
    tenant it was created in, and addresses it from here on; ``disabled`` stops all of its locations.
    It has no address and no credential, so nothing can sign in as it; it is reached only by
    :meth:`LinkedIdentities.principal_for` with a location's identity, which answers a
    :data:`~rb2.core.principal.SERVICE_ACCOUNT` principal.

    ``origin`` says how the account came to exist (ADR 0223): ``automatic`` when a policy created it,
    ``manual`` when an operator did, ``unknown`` when nothing recorded it — every account from before
    this field, which is never guessed from a name or an id. Written with the account, never changed
    by reusing it. ``origin_source`` names what created it (``slack-location-auto-create``)."""

    user_id: str
    tenant_key: str
    name: str
    roles: tuple[str, ...] = ()
    disabled: bool = False
    origin: str = ORIGIN_UNKNOWN
    origin_source: str | None = None
    created_at: str | None = None

    @property
    def kind(self) -> str:
        return SERVICE_ACCOUNT


@runtime_checkable
class ServiceAccounts(Protocol):
    """The identity contributor's record of service accounts and which locations are assigned to
    them (ADR 0220) — the optional half of its request-free resolver that a channel's administration
    writes through. Implemented by the same object as :class:`LinkedIdentities`, because a location is
    resolved by the very read a linked person is: an identity row pointing at an account.

    ``provision_location`` assigns the location ``(provider, subject)`` to the service account named
    ``service_account``, creating that account with ``roles`` when the tenant has none of that name,
    of origin ``manual`` and recording ``origin_source``.
    An account that exists keeps its roles, disabled bit and origin, and a location already assigned
    elsewhere moves. It refuses (:class:`LinkRefused`) a subject already proving a *person*, and a location
    assigned in a different tenant: an account is never moved between tenants.
    ``update_service_account`` changes an existing account's roles or disabled bit and answers ``None``
    for an unknown name. ``location`` reads the account a location is assigned to, and
    ``service_accounts`` lists a tenant's, for the console.
    """

    async def provision_location(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: Sequence[str],
        origin_source: str | None = None,
    ) -> ServiceAccount: ...

    async def update_service_account(
        self,
        *,
        tenant_key: str,
        name: str,
        roles: Sequence[str] | None = None,
        disabled: bool | None = None,
    ) -> ServiceAccount | None: ...

    async def location(self, provider: str, subject: str) -> ServiceAccount | None: ...

    async def service_accounts(self, tenant_key: str) -> Sequence[ServiceAccount]: ...


@dataclass(frozen=True)
class LocationCreated:
    """What :meth:`LocationCreation.create_location_if_absent` answers: the service account ``(provider,
    subject)`` is assigned to now, and whether that assignment is *this* creation's — made by this
    call, or by an earlier call that presented the same ``creation_key`` (a retry after a partial
    failure). ``created`` false is an assignment that was already there for another reason, which a
    caller must leave exactly as it is. ``account_created`` says something else: whether this call
    made the *account*, which assigning a location to an existing one does not (ADR 0223)."""

    account: ServiceAccount
    created: bool
    account_created: bool = False


@runtime_checkable
class LocationCreation(Protocol):
    """The optional, create-only half of an identity contributor's location record (ADR 0207, ADR
    0218): assign a location when it has no assignment, and never change one it has.

    Kept apart from :class:`ServiceAccounts` on purpose. ``provision_location`` is an administrator's
    write — it moves a location — and a contributor without this capability keeps every manual
    operation; only an automatic policy that must not touch an existing assignment needs it, and fails
    closed without it.

    ``create_location_if_absent`` runs in one transaction: no identity row for ``(provider, subject)``
    → the location is assigned to ``service_account``, created with ``roles`` and origin ``automatic`` if
    the tenant has none of that name, stamped with ``creation_key``, ``created=True``; a location carrying the same
    ``creation_key`` → as it is, ``created=True``; any other assignment → as it is, ``created=False``.
    Refuses (:class:`LinkRefused`) a subject proving a person, or a location assigned in another
    tenant."""

    async def create_location_if_absent(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: Sequence[str],
        creation_key: str,
        origin_source: str | None = None,
    ) -> LocationCreated: ...


@dataclass(frozen=True)
class AccountRecord:
    """One account as an identity contributor lists it for the console (ADR 0223): the structured
    facts the Users and Service accounts lists, their filters and their bulk selection read. ``kind``
    is the only thing that says person or service account — never an id's prefix or a name. ``origin``
    is ``None`` on a person and a :class:`ServiceAccount` origin otherwise. ``roles`` and ``disabled``
    are the contributor's own view; an :class:`~rb2.core.scopes.AccountAccess` row wins over them."""

    user_id: str
    tenant_key: str
    kind: str
    name: str | None = None
    email: str | None = None
    email_verified: bool = False
    origin: str | None = None
    origin_source: str | None = None
    disabled: bool = False
    pending: bool = False
    roles: tuple[str, ...] = ()
    created_at: str | None = None


@runtime_checkable
class AccountInventory(Protocol):
    """Every account of a tenant, people and service accounts alike — optional, implemented by the
    same object as :class:`LinkedIdentities`, because whoever keeps the accounts is the one who can
    say which exist and what kind each is."""

    async def accounts(self, tenant_key: str) -> Sequence[AccountRecord]: ...


#: The prefix every service account key carries, so a bearer of this kind is recognised before it is
#: looked up — and so a key pasted somewhere it should not be is findable by a secret scanner.
SERVICE_ACCOUNT_KEY_PREFIX = "ragbits_sk_"


@dataclass(frozen=True)
class ServiceAccountKey:
    """One key a service account is reached by over HTTP (ADR 0266), as the identity contributor lists
    it: never the secret, which exists only in what :meth:`ServiceAccountKeys.mint_key` answers once.

    ``resource`` is the URL the key was minted for — an MCP channel's endpoint — and the only place it
    is accepted: a request outside that path is refused, so a key for one channel opens no other route.
    ``prefix`` is the key's first characters, for a person to tell keys apart. ``created_by`` is the
    operator the launcher stamped; ``last_used_at`` is recorded at most once a minute."""

    id: str
    tenant_key: str
    service_account: str
    label: str
    resource: str
    prefix: str
    created_at: str | None = None
    created_by: str | None = None
    last_used_at: str | None = None


@runtime_checkable
class ServiceAccountKeys(Protocol):
    """The identity contributor's keys for service accounts (ADR 0266) — optional, implemented by the
    same object as :class:`ServiceAccounts`, because a key is a credential for an account it keeps and
    only it can say a presented one is good.

    ``mint_key`` answers the key and its secret, creating the service account named ``service_account``
    with ``roles`` when the tenant has none of that name (origin ``manual``, ``origin_source``), exactly
    as :meth:`ServiceAccounts.provision_location` does; an existing account keeps what it holds. It
    refuses (:class:`LinkRefused`) a name that is not a service account's. ``keys`` lists a tenant's,
    for one ``resource`` when given; ``revoke_key`` removes one and answers it, or ``None`` when the
    tenant has no such key. A revoked key is refused on its next request."""

    async def mint_key(
        self,
        *,
        tenant_key: str,
        service_account: str,
        label: str,
        resource: str,
        by: str,
        roles: Sequence[str] = (),
        origin_source: str | None = None,
    ) -> tuple[ServiceAccountKey, str]: ...

    async def keys(self, tenant_key: str, resource: str | None = None) -> Sequence[ServiceAccountKey]: ...

    async def revoke_key(self, *, tenant_key: str, key_id: str, by: str) -> ServiceAccountKey | None: ...


async def resolve_linked_identity(
    resolvers: Sequence[LinkedIdentities], provider: str, subject: str
) -> IdentityOutcome:
    """Walk ``resolvers`` in order for ``(provider, subject)`` — the request-free twin of the HTTP
    chain in :func:`rb2.serve.identity.get_principal`, with the same load-bearing rule: a
    ``Rejected`` answer ends the walk, so a link to a disabled account can never fall through to a
    later resolver (the no-auth hatch, when installed, is last). Falling off the end is ``Absent``:
    nobody knows this subject, which is the answer that makes a channel offer to connect.
    """
    for resolver in resolvers:
        match await resolver.principal_for(provider, subject):
            case Resolved() as resolved:
                return resolved
            case Rejected() as rejected:
                return rejected
            case Absent():
                continue
            case unexpected:
                # The same refusal `get_principal` makes, for the same reason: a resolver returning
                # `None` would otherwise slip past every case, and with the hatch installed the
                # caller would be handed the dev principal.
                raise TypeError(
                    f"{type(resolver).__name__}.principal_for returned {unexpected!r}, which is not an "
                    "IdentityOutcome (Resolved, Absent or Rejected)"
                )
    return Absent()


@dataclass(frozen=True)
class IdentityContribution:
    """Everything one extension contributes to identity, as a unit.

    ``providers`` are tried **in the order given** — precedence is a security property, so it is
    the contributing extension's to state, not something the extension-ordering rules decide by
    sorting ids alphabetically.

    ``directory`` is a factory over the app's :class:`rb2.db.Database`, since the directory reads
    tables and core holds the one database handle. It rides here rather than in a slot of its own
    so that an extension cannot register a principal resolver and a user table that disagree about
    who exists.

    ``linked_identities`` is the request-free half (ADR 0186), a factory over the database for the
    same reason, and in the same unit for the same reason again: who a linked subject *is* must be
    answered by the tables that say who exists, not by a second extension's opinion of them.
    """

    providers: Sequence[IdentityProvider]
    directory: Callable[[Database], UserDirectory] | None = None
    linked_identities: Callable[[Database], LinkedIdentities] | None = None


# --- the no-auth escape hatch ----------------------------------------------------------------------

#: Forces :class:`NoAuthProvider` on even when identity extensions are installed. A server with no
#: identity extension installed uses it regardless.
NO_AUTH_ENV = "RAGBITS_AUTH_DISABLED"


def no_auth_enabled() -> bool:
    """Whether the operator explicitly asked for the no-auth dev principal (:data:`NO_AUTH_ENV`)."""
    load_env()
    return os.getenv(NO_AUTH_ENV, "").lower() in ("1", "true", "yes")


def dev_principal() -> Principal:
    """The synthetic caller :class:`NoAuthProvider` hands out.

    Honours ``RAGBITS_TENANT_ID``/``RAGBITS_USER_ID`` rather than fixed literals, so tests and local dev
    that pin a per-run tenant/user keep working under the escape hatch.
    """
    return Principal(user_id=default_user(), tenant_key=default_tenant(), anonymous=True)


class NoAuthProvider:
    """Answers every request with the same synthetic dev principal.

    This is the whole of the ``RAGBITS_AUTH_DISABLED`` escape hatch. It used to be a fallback branch
    *inside* ``get_principal``, live even on a server with Google OAuth2 fully configured; as a
    provider it is an object that is either in the chain or is not, and when it is not there is no
    bypass path in the code at all.

    It refuses to construct on a non-localhost ``http://`` origin. Previously that combination —
    a real deployment, reachable over plain HTTP, accepting every request as an administrator —
    produced a log line and carried on. A kill switch that cannot be flipped in production is the
    point; failing the boot that can still fix it is the only moment the operator is listening.
    """

    def __init__(self) -> None:
        if base_url_is_insecure():
            raise RuntimeError(
                f"{NO_AUTH_ENV} is set, but BASE_URL is a non-localhost http:// origin ({base_url()}) "
                "— that is a reachable deployment accepting every request as a synthetic "
                "administrator. Unset "
                f"{NO_AUTH_ENV}, or point BASE_URL at localhost for local development."
            )

    async def resolve(self, request: Request) -> IdentityOutcome:
        return Resolved(dev_principal())

    # The request-free half (ADR 0186), so the hatch is one object in both chains rather than a
    # branch in either: a channel with no request gets the same synthetic caller a browser does.
    async def principal_for(self, provider: str, subject: str) -> IdentityOutcome:
        return Resolved(dev_principal())

    async def link(
        self,
        *,
        user_id: str,
        tenant_key: str,
        provider: str,
        subject: str,
        email: str | None,
        email_verified: bool,
    ) -> None:
        # Honest rather than silent: under the hatch every caller is the one dev principal, so a
        # link would record nothing anyone could later be told apart by.
        raise LinkRefused(
            f"This server does not tell users apart ({NO_AUTH_ENV} is set), so there is no account to link to."
        )

    async def unlink(self, *, user_id: str, provider: str) -> int:
        return 0


# --- what an app can answer without authenticating anyone ---------------------------------------


def no_auth_installed(app: Any) -> bool:
    """Whether this app's provider chain ends in the no-auth escape hatch.

    A property of the app, answerable without resolving anyone — which is the point. A route that
    deliberately has no caller to authenticate (an OAuth2 provider redirecting a browser back, with
    no cookie and no bearer token) still needs to know that this deployment cannot tell users
    apart, and asking ``get_principal`` would 401 it before it could act.

    Prefer ``principal.anonymous`` wherever a principal is already in hand: it answers the same
    question about the caller actually making *this* request.
    """
    return any(isinstance(provider, NoAuthProvider) for provider in getattr(app.state, "identity_providers", ()))


#: What a client is told when nothing on this server can sign anyone in.
_NO_SIGN_IN: dict[str, Any] = {"enabled": False, "auth_types": [], "oauth2_providers": []}


def sign_in_description(app: Any) -> dict[str, Any]:
    """What ``/api/config`` tells a browser about signing in to this server.

    Published on ``app.state.authentication`` by whichever identity extension can actually *run* a
    sign-in flow, exactly as the connections extension publishes its catalog on
    ``app.state.connections``. Core serves the payload without knowing what an ``AuthConfig`` is or
    that an OAuth2 provider has a ``name`` — it used to read both, which was the last place core
    knew the Google package existed (ADR 0039).

    Browser sign-in belongs to the launcher (ADR 0195). If an identity extension publishes no
    description, the default still names launcher authority; it does not invent application-owned
    browser flows. The launcher supplies the provider offers to the auth extension.

    Answers "no sign-in" whenever the no-auth escape hatch is installed, whatever an extension
    published: under the hatch every request is already the dev principal, so a client told auth is
    on would render a sign-in screen that cannot change the answer — an app you could not use and
    could not sign into. Asks the *app* rather than re-reading the environment, for the reason
    :func:`no_auth_installed` documents.

    Returns a fresh dict every call: the caller owns the payload it is about to serialize, and a
    shared module-level default would be one in-place edit away from changing every later response.
    """
    if no_auth_installed(app):
        return dict(_NO_SIGN_IN)
    published = getattr(app.state, "authentication", None)
    return (
        dict(published)
        if published
        else {"enabled": True, "authority": "launcher", "providers": [], "auth_types": [], "oauth2_providers": []}
    )


def user_directory(app: Any) -> UserDirectory | None:
    """This app's user directory, or ``None`` when no installed extension contributes one.

    Takes the FastAPI app rather than the request: the two callers that need it off the request
    path (naming a turn's author mid-stream) have the app and no request to hand.

    ``None`` is a coherent state, not a failure: a server with no identity extension cannot name
    users, and the routes that would need to (sharing) refuse the request rather than guess.
    """
    factory = getattr(app.state, "user_directory", None)
    return factory(app.state.db) if factory is not None else None


def account_inventory(app: Any) -> AccountInventory | None:
    """This app's account inventory (ADR 0223), or ``None`` when its identity contributor keeps none."""
    resolver = linked_identities(app)
    return resolver if isinstance(resolver, AccountInventory) else None


def linked_identities(app: Any) -> LinkedIdentities | None:
    """This app's request-free identity resolver (ADR 0186), or ``None`` when no installed extension
    contributes one — the same shape as :func:`user_directory`, for the same off-request callers.
    The runtime holds the resolved chain (hatch included); this is the contributor's object alone."""
    factory = getattr(app.state, "linked_identities", None)
    return factory(app.state.db) if factory is not None else None
