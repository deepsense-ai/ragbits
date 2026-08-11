"""Shared types for the auth capability.

``User``/``Session``/``AuthenticationResponse``/``SessionStore`` are from the ``feature/google-sso``
exploration branch's ``packages/auth`` (framework-agnostic, no FastAPI imports). Two deltas from that
source: ``SessionStore.upsert_user`` gains ``user_id``/``picture``/``hd``/``provider`` params (durable
profile data that used to live only in the ephemeral session blob — see ``session_store.py``), and
``Principal`` is new — the resolved-identity shape ``get_principal`` returns.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class User(BaseModel):
    user_id: str
    username: str
    email: str | None = None
    full_name: str | None = None
    groups: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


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


class SessionStore(ABC):
    @abstractmethod
    async def create_session(self, session: Session) -> str: ...

    @abstractmethod
    async def get_session(self, session_id: str) -> Session | None: ...

    @abstractmethod
    async def delete_session(self, session_id: str) -> bool: ...

    @abstractmethod
    async def save_oauth_state(self, state: str, return_to: str | None = None) -> None: ...

    @abstractmethod
    async def consume_oauth_state(self, state: str) -> tuple[bool, str | None]:
        """``(True, return_to)`` if ``state`` was valid and is now consumed; ``(False, None)``
        if unknown, expired, or already consumed."""
        ...

    @abstractmethod
    async def upsert_user(
        self,
        *,
        user_id: str,
        email: str | None,
        name: str,
        picture: str | None = None,
        hd: str | None = None,
        provider: str | None = None,
        tenant_key: str | None = None,
        email_verified: bool | None = None,
    ) -> None: ...

    @abstractmethod
    async def cleanup_expired(self) -> None: ...


@dataclass
class Principal:
    """Who a request is for, resolved by ``get_principal`` (session cookie or embed bearer token).

    ``tenant_key`` is the calling app's ``tenant_id`` for this request — see ``backends.py``'s
    tenant-key derivation for how it's computed once, at sign-in/mint time.

    ``email_verified`` says whether the identity provider vouched for ``email`` (the same signal
    ``derive_tenant_key`` gates on). Sharing only lets a *verified* email widen access — an
    email-bound invite requires it at redemption — so an unverified or embed-token principal
    (no verified email) cannot claim an invite bound to someone else's address.
    """

    user_id: str
    tenant_key: str
    email: str | None = None
    email_verified: bool = False
    groups: list[str] = dc_field(default_factory=list)


@dataclass(frozen=True)
class DirectoryUser:
    """A user resolved from the durable ``auth_users`` directory — e.g. by email, to invite them to a
    shared conversation (@nb/task/0013). Distinct from ``User`` (the auth-time identity carrying
    groups/metadata) and ``Principal`` (a request's resolved identity): it holds only what the
    directory persists, and only what the caller needs to grant access — who they are and which
    tenant they belong to. ``tenant_key`` is ``None`` for a user who signed in before the column
    existed and hasn't signed in since. ``email_verified`` mirrors ``auth_users.email_verified`` —
    ``get_user_by_email`` only ever resolves a *verified* row, so this is ``True`` for any directory
    user it returns."""

    user_id: str
    email: str | None
    name: str | None
    tenant_key: str | None
    email_verified: bool = False
