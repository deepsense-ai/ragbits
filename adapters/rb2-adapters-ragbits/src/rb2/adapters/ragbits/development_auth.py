"""Explicit local password identities for applications migrating from Ragbits."""

from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from ragbits.chat.auth.backends import ListAuthenticationBackend
from ragbits.chat.auth.types import SessionStore, User


class DevelopmentPasswordBackend(ListAuthenticationBackend):
    """Verify a developer's password and use an application-supplied identity.

    This is a local development fixture, not proof of ownership of an upstream
    account. It never acquires or copies that account's integration credentials.
    """

    def __init__(
        self,
        *,
        username: str,
        password: str,
        user: User,
        session_store: SessionStore,
        frontend_url: str,
        production: bool,
        session_expiry_hours: int = 24,
    ) -> None:
        if production or not self._loopback(urlsplit(frontend_url).hostname):
            raise ValueError("Development password authentication requires a local, non-production deployment")
        if not username or not password or not user.user_id:
            raise ValueError("Development authentication requires a username, password and mapped user id")
        super().__init__(
            users=[{"username": username, "password": password}],
            session_store=session_store,
            session_expiry_hours=session_expiry_hours,
        )
        # The base hashes the password; keep the application's concrete user model.
        self.users[username]["user"] = user.model_copy(
            update={"metadata": {**user.metadata, "development_identity": True}}
        )

    @staticmethod
    def _loopback(host: str | None) -> bool:
        if host == "localhost":
            return True
        try:
            return ip_address(host or "").is_loopback
        except ValueError:
            return False

    @classmethod
    def require_local_request(cls, request: Request) -> None:
        """Refuse remote use, including existing sessions and spoofed Host headers."""
        if not cls._loopback(request.url.hostname) or not cls._loopback(
            request.client.host if request.client else None
        ):
            raise HTTPException(status_code=403, detail="Development authentication is local only")
