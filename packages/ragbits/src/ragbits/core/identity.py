"""The identity seam: who a request is *for*, resolved without core knowing how.

Core needs two things from whatever authenticates a deployment, and historically got both by
importing ``rb2.auth`` directly — which is why six extension distributions ended up depending on
a Google OAuth2 package none of them use (@nb/task/0059):

- **a principal** — who is calling, and which tenant they read and write under
  (:class:`~rb2.core.principal.Principal`);
- **a directory** — who *other* people are, so a share can name them (:class:`UserDirectory`).

Both arrive from an installed extension through ``Extension.identity`` (see
:mod:`rb2.core.extension`), a **core-space** part in @nb/adr/0041's taxonomy: it serves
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
from typing import TYPE_CHECKING, Any, Protocol

from rb2.config import base_url, base_url_is_insecure, default_tenant, default_user, load_env

from .principal import Principal

if TYPE_CHECKING:
    from fastapi import Request
    from rb2.db import Database

__all__ = [
    "Absent",
    "DirectoryUser",
    "IdentityContribution",
    "IdentityOutcome",
    "IdentityProvider",
    "NoAuthProvider",
    "Principal",
    "Rejected",
    "Resolved",
    "UserDirectory",
    "dev_principal",
    "no_auth_enabled",
    "no_auth_installed",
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
    """

    providers: Sequence[IdentityProvider]
    directory: Callable[[Database], UserDirectory] | None = None


# --- the no-auth escape hatch ----------------------------------------------------------------------

#: Turns :class:`NoAuthProvider` on. Never a silent default: absent this variable, a server with no
#: identity extension installed 401s every protected route rather than inventing a caller.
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
    knew the Google package existed (@nb/adr/0045).

    Contributing identity and offering a sign-in flow are different claims, so they are different
    slots. An extension that only *verifies* credentials it was handed — an embed token, a signed
    header — contributes providers and publishes nothing here, and a client is correctly told there
    is no sign-in to offer rather than being shown a screen with no button behind it.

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
    return dict(published) if published else dict(_NO_SIGN_IN)


def user_directory(app: Any) -> UserDirectory | None:
    """This app's user directory, or ``None`` when no installed extension contributes one.

    Takes the FastAPI app rather than the request: the two callers that need it off the request
    path (naming a turn's author mid-stream) have the app and no request to hand.

    ``None`` is a coherent state, not a failure: a server with no identity extension cannot name
    users, and the routes that would need to (sharing) refuse the request rather than guess.
    """
    factory = getattr(app.state, "user_directory", None)
    return factory(app.state.db) if factory is not None else None
