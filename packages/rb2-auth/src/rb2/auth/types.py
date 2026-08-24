"""Shared types for the auth capability: the records this package owns.

``User``/``Session``/``AuthenticationResponse``/``SessionStore`` are from the ``feature/google-sso``
exploration branch's ``packages/auth`` (framework-agnostic, no FastAPI imports), with one delta:
``SessionStore.upsert_user`` gains ``user_id``/``picture``/``hd``/``provider`` params (durable
profile data that used to live only in the ephemeral session blob — see ``session_store.py``).

``Principal`` and ``DirectoryUser`` are **not** here. They are the shapes core reads identity
through, so they live in :mod:`rb2.core.principal` and :mod:`rb2.core.identity` and are
re-exported below — this package supplies them, it does not define what they are
(@nb/task/0059, @nb/adr/0045).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

# Re-exported, not defined: this package *supplies* an identity, core says what one is. Taken from
# `rb2.core.*` rather than the `rb2.serve.identity` bundle every other consumer uses, because
# this module is deliberately framework-agnostic and that bundle imports FastAPI.
from rb2.core.identity import DirectoryUser
from rb2.core.principal import Principal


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


__all__ = [
    "AuthenticationResponse",
    "DirectoryUser",
    "Principal",
    "Session",
    "SessionStore",
    "User",
]
