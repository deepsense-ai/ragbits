"""Google (or any OAuth2) authentication backend, backed by embedded rb2-db sessions.

From the ``feature/google-sso`` exploration branch — framework-agnostic, no FastAPI imports. Deltas
from that source: the ``session_store`` constructor arg is now typed as ``AuthSessionStore`` (the
rb2-db rewrite, see ``session_store.py``); ``authenticate_with_token`` computes
``User.metadata["tenant_key"]`` right after resolving the user — the Google Workspace hosted-domain
claim (``hd``) when present, else the user's own id, so tenant scoping is decided once, at
authentication time, never re-derived from a possibly-stale claim later; and a new ``AuthConfig``
dataclass holds the backend's static configuration for ``app.state``, building a fresh
``OAuth2AuthenticationBackend`` per request over the process-wide :class:`rb2.db.Database`
(see :meth:`AuthConfig.backend`).
"""

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from rb2.db import Database

from .config import ADMIN_ROLE
from .google_groups import fetch_google_groups
from .providers import OAuth2Provider
from .session_store import AuthSessionStore
from .types import AuthenticationResponse, Session, User

logger = logging.getLogger(__name__)


def new_session(
    user: User, *, provider: str, expiry_hours: int, oauth_token: str = "", token_type: str = "Bearer"
) -> Session:
    """A fresh, unsaved :class:`Session` for ``user``.

    Shared by every way in, and that is the point: the cookie a caller ends up holding, the lifetime
    it has, and the row ``get_principal`` later reads must not depend on which provider issued it.
    When those drifted they drifted quietly — a session that authenticates but expires on a
    different schedule looks fine until the day it doesn't.

    ``oauth_token`` defaults to empty because no provider here stores a live upstream token (see the
    note in :meth:`OAuth2AuthenticationBackend.authenticate_with_token`); the local password provider
    has none to store at all.
    """
    now = datetime.now(timezone.utc)
    return Session(
        session_id=secrets.token_urlsafe(32),
        user=user,
        provider=provider,
        oauth_token=oauth_token,
        token_type=token_type,
        created_at=now,
        expires_at=now + timedelta(hours=expiry_hours),
    )


def derive_tenant_key(user: User) -> str:
    """Google Workspace hosted domain (shared by every member of that org) when present and
    verified, else the user's own id (personal Gmail accounts stay isolated from everyone else —
    the safe default). ``verified_email`` is checked alongside ``hd`` since an unverified email
    is not a trustworthy basis for putting a user in a shared tenant."""
    hd = user.metadata.get("hd")
    if hd and user.metadata.get("verified_email"):
        return str(hd)
    return user.user_id


class OAuth2AuthenticationBackend:
    """Google (or any OAuth2) authentication backend backed by rb2-db sessions."""

    def __init__(
        self,
        session_store: AuthSessionStore,
        provider: OAuth2Provider,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        session_expiry_hours: int = 24,
        ggg_url: str | None = None,
        ggg_token: str | None = None,
    ) -> None:
        self.session_store = session_store
        self.provider = provider
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri.rstrip("/")
        self.session_expiry_hours = session_expiry_hours
        self.ggg_url = ggg_url
        self.ggg_token = ggg_token

    def generate_authorize_url(self) -> tuple[str, str]:
        """Return (authorize_url, state). Caller must persist the state before redirecting."""
        state = secrets.token_urlsafe(32)
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": self.provider.scope,
            "state": state,
            "prompt": "select_account",
            "access_type": "online",
        }
        authorize_url = f"{self.provider.authorize_url}?{urlencode(params)}"
        return authorize_url, state

    async def exchange_code_for_token(self, code: str) -> str | None:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    self.provider.token_url,
                    data={
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.redirect_uri,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                if response.status_code != 200:  # noqa: PLR2004
                    # Cap the logged body: normally an error JSON, but a misbehaving provider could
                    # echo the request (which carries the client_secret/code) — don't log it whole.
                    logger.error("Token exchange failed: HTTP %d — %s", response.status_code, response.text[:500])
                    return None
                return response.json().get("access_token")
        except Exception:
            logger.exception("Token exchange error")
            return None

    async def authenticate_with_token(self, access_token: str, token_type: str = "Bearer") -> AuthenticationResponse:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    self.provider.user_info_url,
                    headers={"Authorization": f"{token_type} {access_token}"},
                )
                if response.status_code != 200:  # noqa: PLR2004
                    return AuthenticationResponse(
                        success=False,
                        error_message=f"Failed to fetch user info: HTTP {response.status_code}",
                    )
                user_data = response.json()

            user: User = self.provider.create_user_from_data(user_data)

            if self.ggg_url and user.email:
                groups = await fetch_google_groups(
                    user.email,
                    ggg_url=self.ggg_url,
                    ggg_token=self.ggg_token,
                )
                user = user.model_copy(update={"groups": groups})

            # Tenant key decided once, here — never re-derived per-request from forwarded claims.
            user = user.model_copy(update={"metadata": {**user.metadata, "tenant_key": derive_tenant_key(user)}})

            await self.session_store.upsert_user(
                user_id=user.user_id,
                email=user.email,
                name=user.full_name or user.username,
                picture=user.metadata.get("picture"),
                hd=user.metadata.get("hd"),
                provider=self.provider.name,
                tenant_key=user.metadata.get("tenant_key"),
                email_verified=bool(user.metadata.get("verified_email")),
            )

            # The live Google access token is deliberately NOT persisted: userinfo and groups were
            # fetched above during this call, nothing reads it back afterwards, and a plaintext ~1h
            # credential sitting in the DB for the 24h session lifetime is pure exposure that buys
            # nothing. Connection *grants* get Fernet-at-rest for the same "credential at rest"
            # reason; the base-login token just shouldn't be stored at all.
            session = new_session(
                user,
                provider=self.provider.name,
                expiry_hours=self.session_expiry_hours,
                token_type=token_type,
            )
            await self.session_store.create_session(session)
            logger.info("User '%s' authenticated via %s", user.username, self.provider.name)
            return AuthenticationResponse(success=True, user=user, session_id=session.session_id)

        except Exception:
            logger.exception("OAuth2 authentication failed")
            return AuthenticationResponse(success=False, error_message="Authentication failed")

    async def validate_session(self, session_id: str) -> AuthenticationResponse:
        try:
            session = await self.session_store.get_session(session_id)
        except Exception:
            logger.exception("Session validation failed")
            return AuthenticationResponse(success=False, error_message="Session validation failed")
        if not session:
            return AuthenticationResponse(success=False, error_message="Invalid or expired session")
        return AuthenticationResponse(success=True, user=session.user)

    async def revoke_session(self, session_id: str) -> bool:
        try:
            return await self.session_store.delete_session(session_id)
        except Exception:
            logger.exception("Session revocation failed")
            return False


@dataclass
class AuthConfig:
    """The backend's static configuration, held on ``app.state.auth_config`` for the app's lifetime.

    Deliberately holds no :class:`~rb2.db.Database` of its own: every request builds a
    short-lived ``OAuth2AuthenticationBackend`` (via :meth:`backend`) over the process-wide
    database the caller already owns — views are cheap and the Database is thread-safe, so
    there is no per-request resource to manage.
    """

    provider: OAuth2Provider
    client_id: str
    client_secret: str
    redirect_uri: str
    session_expiry_hours: int = 24
    ggg_url: str | None = None
    ggg_token: str | None = None
    #: The project-local roles an operator may assign, ``ADMIN_ROLE`` first. Carried here rather
    #: than re-read from the environment per request so an explicitly-constructed config (a test,
    #: an app that builds its own) declares its vocabulary the same way a deployed one does.
    roles: tuple[str, ...] = (ADMIN_ROLE,)

    def backend(self, db: Database) -> OAuth2AuthenticationBackend:
        return OAuth2AuthenticationBackend(
            session_store=AuthSessionStore(db),
            provider=self.provider,
            client_id=self.client_id,
            client_secret=self.client_secret,
            redirect_uri=self.redirect_uri,
            session_expiry_hours=self.session_expiry_hours,
            ggg_url=self.ggg_url,
            ggg_token=self.ggg_token,
        )
