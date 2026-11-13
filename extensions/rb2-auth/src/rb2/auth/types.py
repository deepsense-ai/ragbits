"""Shared types for the auth capability: the records this package owns.

``User``/``Session``/``AuthenticationResponse``/``SessionStore`` are from the ``feature/google-sso``
exploration branch's ``packages/auth`` (framework-agnostic, no FastAPI imports), with one delta:
``SessionStore.upsert_user`` has grown, in two rounds.

First, durable profile data that used to live only in the ephemeral session blob —
``user_id``/``picture``/``hd``/``provider`` (see ``session_store.py``). Then linking (retired record 0069; current contract: ADR 0237):
``tenant_key``, stamped once at creation; ``subject``, the provider's own opaque id for this
person, which is what an ``auth/identities`` row maps onto the account; and ``email_verified``,
which decides whether a sign-in may reach an account by address at all. The return type widened
with them — ``ResolvedAccountLike`` rather than the bare user row, because linking means the
account a sign-in lands on is no longer the id the caller passed in, and the tenant it carries is
whatever was stamped at creation rather than whatever this sign-in asserted.

``Principal`` and ``DirectoryUser`` are **not** here. They are the shapes core reads identity
through, so they live in :mod:`rb2.core.principal` and :mod:`rb2.core.identity` and are
re-exported below — this package supplies them, it does not define what they are
(ADR 0039).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any, ClassVar, Protocol, TypeVar

from pydantic import BaseModel, Field
from rb2.ext import Principal

# Re-exported, not defined: this package *supplies* an identity, core says what one is. Taken from
# `rb2.core.*` rather than the `rb2.serve.identity` bundle every other consumer uses, because
# this module is deliberately framework-agnostic and that bundle imports FastAPI.
from rb2.ext.identity import DirectoryUser


class User(BaseModel):
    #: The account this sign-in belongs to: a normalized, verified email address (retired record 0069; current contract: ADR 0237).
    #: One person is one row, whichever provider they came through.
    user_id: str
    #: The provider's own opaque id for this person (`sub`, Google's `id`, or the local address).
    #: Not the account id: linking exists precisely because one account has several of these.
    subject: str | None = None
    username: str
    email: str | None = None
    full_name: str | None = None
    groups: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    #: Of the fields a subclass adds, the ones ``/api/auth/user`` may report to the browser. Empty by
    #: default: what an application knows about a person is server-side until it says otherwise, the
    #: same way ``metadata`` never leaves. Publishing a field is a decision; not publishing never leaks.
    public_fields: ClassVar[frozenset[str]] = frozenset()


#: The application's user model: :class:`User`, or a subclass that adds the fields the app needs.
#: A provider's ``user_factory`` returns it and ``auth(user_model=...)`` restores it from a session,
#: so the app's fields survive the round trip through ``auth/sessions``.
TUser = TypeVar("TUser", bound=User)


class Session(BaseModel):
    session_id: str
    user: User
    provider: str
    oauth_token: str
    token_type: str
    created_at: datetime
    expires_at: datetime


class AuthenticationResponse(BaseModel):
    success: bool
    user: User | None = None
    session_id: str | None = None
    error_message: str | None = None
    #: Set when the application's factory refused the sign-in (:class:`SignInRefused`): the status
    #: the caller should answer with, so a refusal keeps its meaning through a backend's response.
    status_code: int | None = None


class SignInRefused(Exception):
    """The application does not admit this sign-in, raised from its ``user_factory``.

    ``status_code`` is what the person is told: 403 when the answer is no (outside an allowlist, a
    provider the app does not take), 503 when the app cannot decide right now (the group service
    that would answer is down) and the person should try again rather than be turned away.
    """

    def __init__(self, detail: str, *, status_code: int = 403) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class ResolvedAccountLike(Protocol):
    """What ``upsert_user`` answers: the account a sign-in landed on, and its stored tenant.

    Structural, so the ABC does not import the store; ``AuthSessionStore`` returns its own
    ``ResolvedAccount`` NamedTuple, which satisfies this.
    """

    @property
    def user_id(self) -> str: ...
    @property
    def tenant_key(self) -> str | None: ...


class SessionStore(ABC):
    @abstractmethod
    async def create_session(self, session: Session) -> str: ...

    @abstractmethod
    async def get_session(self, session_id: str) -> Session | None: ...

    @abstractmethod
    async def delete_session(self, session_id: str) -> bool: ...

    @abstractmethod
    async def save_oauth_state(
        self,
        state: str,
        return_to: str | None = None,
        code_verifier: str | None = None,
        nonce: str | None = None,
    ) -> None: ...

    @abstractmethod
    async def consume_oauth_state(self, state: str) -> tuple[bool, str | None, str | None, str | None]:
        """``(valid, return_to, code_verifier, nonce)`` — valid exactly once;
        ``(False, None, None, None)`` if unknown, expired, or already consumed."""
        ...

    @abstractmethod
    async def upsert_user(
        self,
        *,
        email: str | None,
        name: str,
        picture: str | None = None,
        hd: str | None = None,
        provider: str | None = None,
        tenant_key: str | None = None,
        email_verified: bool | None = None,
        subject: str | None = None,
        # ADR 0237: the issuer the identity is pinned to, and what this provider's group mapping
        # derived at this sign-in (``None`` for a provider without one).
        issuer: str | None = None,
        group_roles: tuple[str, ...] | None = None,
        group_roles_max_age: timedelta | None = None,
    ) -> ResolvedAccountLike: ...

    @abstractmethod
    async def cleanup_expired(self) -> None: ...


__all__ = [
    "AuthenticationResponse",
    "DirectoryUser",
    "Principal",
    "Session",
    "SessionStore",
    "SignInRefused",
    "TUser",
    "User",
]
