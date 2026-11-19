"""Ragbits session-auth host for applications retaining Ragbits authentication backends."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Protocol, runtime_checkable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from rb2.adapter import FixedWindowLimit
from rb2.ext import Extension, Server, ServerContext

from ragbits.chat.auth.backends import MultiAuthenticationBackend, OAuth2AuthenticationBackend
from ragbits.chat.auth.base import AuthenticationBackend
from ragbits.chat.auth.oauth2_providers import OAuth2Provider, OAuth2Providers
from ragbits.chat.auth.types import OAuth2Credentials, User, UserCredentials
from ragbits.chat.config import SESSION_COOKIE_NAME

from .auth_destination import ReturnDestination
from .development_auth import DevelopmentPasswordBackend

logger = logging.getLogger(__name__)

__all__ = ["OAuth2Provider", "OAuth2Providers", "SessionAuth", "User"]


class SessionIdentity(Protocol):
    async def require_user(self, request: Request) -> User | None: ...


class OAuthAuthorization(Protocol):
    @property
    def destination(self) -> str: ...


@runtime_checkable
class OAuthStateStore(Protocol):
    async def issue_oauth_state(self, provider: str, state: str, destination: str) -> None: ...

    async def consume_oauth_state(self, provider: str, state: str) -> OAuthAuthorization | None: ...


class SessionAuth:
    """Keep the existing session cookie and OAuth backend across server migrations."""

    def __init__(
        self,
        backend: AuthenticationBackend | None,
        *,
        identity: SessionIdentity,
        frontend_url: str,
        secure_cookie: bool,
        after_login: Callable[[str], str] | None = None,
        user_model: type[User] = User,
        oauth_states: OAuthStateStore | None = None,
    ) -> None:
        self._oauth_states = oauth_states
        self._identity = identity
        self._backend = backend
        self._frontend = frontend_url.rstrip("/")
        self._secure = secure_cookie
        self._after_login = after_login
        self._user_model = user_model
        self._login_limit = FixedWindowLimit(30, window_seconds=60)
        oauth = backend.get_oauth2_backends() if isinstance(backend, MultiAuthenticationBackend) else []
        if isinstance(backend, OAuth2AuthenticationBackend):
            oauth = [backend]
        self._oauth = {item.provider.name: item for item in oauth}

    def extension(self) -> Extension:
        """Own auth routing, sign-in configuration and maintenance in the composed host."""
        return Extension("auth", server=Server(routers=(self.router(),), lifespan=self._lifespan))

    @asynccontextmanager
    async def _lifespan(self, ctx: ServerContext) -> AsyncGenerator[None]:
        # Core reads this slot itself (`rb2.core.identity.sign_in_description`, for `/api/config`).
        ctx.app.state.authentication = self.sign_in_description()
        async with self.lifespan():
            yield

    def router(self) -> APIRouter:
        """Build auth routes without creating another application or lifespan."""
        router = APIRouter()
        router.add_api_route("/api/auth/user", self.current_user, methods=["GET"])
        router.add_api_route("/api/auth/login", self.login, methods=["POST"])
        router.add_api_route("/api/auth/logout", self.logout, methods=["POST"])
        router.add_api_route("/api/auth/authorize/{provider}", self.authorize, methods=["GET"])
        router.add_api_route("/api/auth/callback/{provider}", self.callback, methods=["GET"])
        return router

    def sign_in_description(self) -> dict[str, object]:
        """Describe only the sign-in flows served by the existing backend."""
        credentials = (
            bool(self._backend.get_credentials_backends())
            if isinstance(self._backend, MultiAuthenticationBackend)
            else self._backend is not None and not isinstance(self._backend, OAuth2AuthenticationBackend)
        )
        providers = [
            {"name": name, "display_name": backend.provider.display_name, "kind": "redirect"}
            for name, backend in self._oauth.items()
        ]
        if credentials:
            providers.append({"name": "password", "display_name": "Username and password", "kind": "credentials"})
        return {
            "enabled": self._backend is not None,
            "auth_types": (["oauth2"] if self._oauth else []) + (["password"] if credentials else []),
            "oauth2_providers": [
                {"name": name, "display_name": backend.provider.display_name} for name, backend in self._oauth.items()
            ],
            "providers": providers,
        }

    async def current_user(self, request: Request) -> JSONResponse:
        """Check the same identity as chat without exposing integration metadata."""
        user = await self._identity.require_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="No authenticated session")
        return JSONResponse(content=self._public_user(user), headers={"Cache-Control": "no-store"})

    def _public_user(self, user: User) -> dict[str, object]:
        validated = self._user_model.model_validate(user.model_dump())
        return validated.model_dump(include={"user_id", "username", "email", "full_name"})

    async def login(self, credentials: UserCredentials, request: Request) -> JSONResponse:
        """Create the same persistent session used by existing integration credentials."""
        if self._backend is None:
            raise HTTPException(status_code=400, detail="Authentication is disabled")
        if isinstance(self._backend, DevelopmentPasswordBackend):
            self._backend.require_local_request(request)
        retry_after = self._login_limit.check(request.client.host if request.client else "unknown")
        if retry_after:
            raise HTTPException(
                status_code=429, detail="Too many login attempts", headers={"Retry-After": str(retry_after)}
            )
        result = await self._backend.authenticate_with_credentials(credentials)
        if not result.success or not result.session_id:
            return JSONResponse(status_code=401, content={"success": False, "error_message": "Invalid credentials"})
        response = JSONResponse(
            content={"success": True, "user": self._public_user(result.user) if result.user else None}
        )
        self._set_cookie(response, result.session_id, self._backend)
        return response

    async def logout(self, request: Request) -> JSONResponse:
        """Revoke the server session before clearing its browser cookie."""
        session_id = request.cookies.get(SESSION_COOKIE_NAME)
        success = True
        if session_id and self._backend is not None:
            success = await self._backend.revoke_session(session_id)
        response = JSONResponse(content={"success": success})
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return response

    async def authorize(self, provider: str, return_to: str | None = None) -> JSONResponse:
        """Issue a provider authorization URL and persist its one-use state and destination."""
        backend = self._provider(provider)
        url, state = backend.generate_authorize_url()
        await self._states().issue_oauth_state(provider, state, ReturnDestination.validate(return_to, self._frontend))
        # This route owns validation in the shared session store, not the v1 process-local map.
        backend.pending_states.pop(state, None)
        return JSONResponse(content={"authorize_url": url, "state": state}, headers={"Cache-Control": "no-store"})

    async def callback(self, provider: str, code: str | None = None, state: str | None = None) -> RedirectResponse:
        """Validate state before exchanging a code, then apply the application continuation."""
        backend = self._provider(provider)
        if not code:
            return self._error("missing_code")
        authorization = await self._states().consume_oauth_state(provider, state) if state else None
        if authorization is None:
            return self._error("invalid_state")
        access_token = await backend.exchange_code_for_token(code)
        if not access_token:
            return self._error("token_exchange_failed")
        result = await backend.authenticate_with_oauth2(
            OAuth2Credentials(access_token=access_token, token_type="Bearer")  # noqa: S106
        )
        if not result.success or not result.session_id:
            return self._error("authentication_failed")
        destination = authorization.destination
        target = ReturnDestination.resolve(destination, self._frontend)
        if self._after_login is not None:
            target = ReturnDestination.resolve(self._after_login(destination), self._frontend)
        response = RedirectResponse(target, status_code=302)
        self._set_cookie(response, result.session_id, backend)
        return response

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        """Own periodic session/state maintenance and join it on shutdown."""
        if self._backend is None:
            yield
            return
        task = asyncio.create_task(self._maintenance())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _maintenance(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(600)
            tick += 1
            try:
                for backend in self._oauth.values():
                    backend.cleanup_expired_states()
                if tick % 6 == 0:
                    store = getattr(self._backend, "session_store", None)
                    cleanup = getattr(store, "cleanup_expired_sessions", None)
                    if cleanup is not None:
                        cleanup()
            except Exception:
                logger.warning("Session/state maintenance failed; it will retry")

    def _provider(self, provider: str) -> OAuth2AuthenticationBackend:
        backend = self._oauth.get(provider)
        if backend is None:
            raise HTTPException(status_code=404, detail="Unknown OAuth provider")
        return backend

    def _states(self) -> OAuthStateStore:
        if self._oauth_states is not None:
            return self._oauth_states
        sessions = getattr(self._backend, "session_store", None)
        if not isinstance(sessions, OAuthStateStore):
            raise HTTPException(status_code=503, detail="OAuth state storage is unavailable")
        return sessions

    def _error(self, code: str) -> RedirectResponse:
        return RedirectResponse(f"{self._frontend}/login?error={code}", status_code=302)

    def _set_cookie(self, response: Response, session_id: str, backend: AuthenticationBackend) -> None:
        response.set_cookie(
            SESSION_COOKIE_NAME,
            session_id,
            httponly=True,
            secure=self._secure,
            samesite="lax",
            path="/",
            max_age=int(getattr(backend, "session_expiry_hours", 24)) * 3600,
        )
