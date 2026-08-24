"""``/api/auth/*`` — the OAuth2/SSO routes plus the embed-token mint endpoint.

From the ``feature/google-sso`` exploration branch's ``router.py``, with three deltas: that version
resolved its backend from a module-global set by a ``configure()`` call (process-global, awkward for
tests / multiple apps) — this one reads ``request.app.state.auth_config`` and builds a
request-scoped backend over the process-wide ``request.app.state.db`` (see ``backends.py``'s
``AuthConfig.backend``). The session
cookie's ``secure`` flag is no longer hardcoded ``True`` — it's ``cookies_secure()``, derived from
``BASE_URL``'s scheme, since a hardcoded ``Secure`` flag means the browser silently never sends the
cookie back over a plain-HTTP origin that isn't literally ``localhost``. And the callback's redirect
target is no longer hardcoded ``"/"`` — a caller-supplied, allowlist-validated ``return_to`` (see
``validate_return_to``) sends the browser back to wherever the frontend actually is, not the bare API.
"""

from __future__ import annotations

import hmac
import logging
from typing import Annotated

from fastapi import APIRouter, Cookie, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from rb2.serve.identity import dev_principal, no_auth_installed
from rb2.serve.launcher import SCOPE_ADMIN, require_launcher

from .backends import AuthConfig
from .config import (
    cookie_path,
    cookies_secure,
    embed_signing_secret,
    validate_return_to,
)
from .embed_tokens import mint_embed_token
from .session_store import AuthSessionStore
from .types import User

logger = logging.getLogger(__name__)

#: Set when ``GET /admin/users`` returned the front of the directory rather than all of it. Absent
#: means the listing is complete — a caller that ignores the header is wrong only when it is capped.
DIRECTORY_TRUNCATED_HEADER = "x-ragbits-directory-truncated"


router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_COOKIE = "session_id"
COOKIE_MAX_AGE = 60 * 60 * 24  # 24 h

SessionIdCookie = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


def _auth_config(request: Request) -> AuthConfig:
    auth_config = getattr(request.app.state, "auth_config", None)
    if auth_config is None:
        raise HTTPException(status_code=503, detail="Auth is not configured on this server")
    return auth_config


# ------------------------------------------------------------------
# Response models
# ------------------------------------------------------------------


class AuthorizeResponse(BaseModel):
    authorize_url: str
    state: str


class UserResponse(BaseModel):
    user_id: str
    username: str
    email: str | None
    full_name: str | None
    groups: list[str]


class EmbedTokenRequest(BaseModel):
    user_id: str
    tenant_key: str | None = None


class EmbedTokenResponse(BaseModel):
    token: str
    expires_in: int


class AdminUserAccess(BaseModel):
    roles: list[str]
    disabled: bool = False


class AdminUserResponse(BaseModel):
    user_id: str
    email: str | None = None
    name: str | None = None
    picture: str | None = None
    provider: str | None = None
    tenant_key: str | None = None
    email_verified: bool | None = None
    roles: list[str] = []
    disabled: bool = False


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------


def _require_launcher(request: Request) -> None:
    """Authenticate the launcher's private project-administration channel."""
    require_launcher(request, SCOPE_ADMIN)


@router.get("/admin/users", response_model=list[AdminUserResponse])
async def list_admin_users(request: Request, response: Response) -> list[dict]:
    """The project's user directory.

    Truncation rides in a header rather than wrapping the body, because the array *is* the wire
    contract here: the console reads it as one, and ``ragbits-conform`` probes this route as the
    launcher-only surface every compliant image serves. A cap is not worth a breaking shape change,
    and a header still lets a caller tell a whole directory from the front of one.
    """
    _require_launcher(request)
    users, truncated = await AuthSessionStore(request.app.state.db).list_users()
    if truncated:
        response.headers[DIRECTORY_TRUNCATED_HEADER] = "true"
    return users


@router.patch("/admin/users/{user_id}", response_model=AdminUserResponse)
async def update_admin_user(user_id: str, body: AdminUserAccess, request: Request) -> dict:
    _require_launcher(request)
    if len(body.roles) > 32 or any(not role or len(role) > 64 for role in body.roles):
        raise HTTPException(status_code=422, detail="Invalid roles")
    updated = await AuthSessionStore(request.app.state.db).update_user_access(
        user_id, roles=body.roles, disabled=body.disabled
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Unknown user")
    return updated


@router.get("/authorize/google", response_model=AuthorizeResponse)
async def authorize_google(request: Request, return_to: str | None = None) -> AuthorizeResponse:
    """Return the Google OAuth2 authorization URL and a CSRF state token.

    ``return_to`` (typically the frontend page that initiated login) is vetted by
    ``validate_return_to`` before being stored — an unrecognized origin is silently dropped, not
    trusted, so the callback can't be turned into an open redirect.
    """
    auth_config = _auth_config(request)
    backend = auth_config.backend(request.app.state.db)
    authorize_url, state = backend.generate_authorize_url()
    await backend.session_store.save_oauth_state(state, return_to=validate_return_to(return_to))
    return AuthorizeResponse(authorize_url=authorize_url, state=state)


@router.get("/callback/google")
async def callback_google(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Handle Google OAuth2 callback, create session, set cookie, redirect to frontend.

    ``code``/``state`` are optional because a denied-consent (or otherwise failed) authorization
    redirects with ``error=...`` and no ``code`` at all (RFC 6749 §4.1.2.1) — that's handled the
    same as any other failed auth attempt (a clean bounce to ``/``), never a 422.
    """
    if error or not code or not state:
        logger.warning("Google OAuth2 callback failed before code exchange (error=%s)", error)
        return RedirectResponse(url="/", status_code=302)

    auth_config = _auth_config(request)
    backend = auth_config.backend(request.app.state.db)
    state_valid, return_to = await backend.session_store.consume_oauth_state(state)
    if not state_valid:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth2 state")

    access_token = await backend.exchange_code_for_token(code)
    if not access_token:
        raise HTTPException(status_code=400, detail="Failed to exchange authorization code")

    auth_response = await backend.authenticate_with_token(access_token)
    if not auth_response.success or not auth_response.session_id:
        raise HTTPException(status_code=401, detail=auth_response.error_message or "Authentication failed")

    redirect = RedirectResponse(url=return_to or "/", status_code=302)
    scoped = cookie_path()
    # Clear a legacy root-scoped session first — the same rule `logout` applies, for the same
    # reason, at the one moment a locked-out user can still reach.
    #
    # A cookie set at `/` before path scoping existed (or by an older deployment on this origin)
    # is *not* replaced by the scoped one: they are two different cookies. Browsers send the
    # more specific path first (RFC 6265 §5.4), so the stale `/` value arrives last and wins in
    # every dict-based cookie parser, including Starlette's. The result is a sign-in that
    # succeeds, issues a good cookie, and still 401s on the very next request — forever, since
    # the only other thing that clears the stale cookie is a logout the user can never reach.
    if scoped != "/":
        redirect.delete_cookie(SESSION_COOKIE, path="/")
    redirect.set_cookie(
        key=SESSION_COOKIE,
        value=auth_response.session_id,
        httponly=True,
        secure=cookies_secure(),
        samesite="lax",
        max_age=COOKIE_MAX_AGE,
        # Scoped to this server's own path so agents proxied onto one origin by the launcher do
        # not overwrite each other's session (see `cookie_path`).
        path=scoped,
    )
    return redirect


@router.post("/logout")
async def logout(request: Request, response: Response, session_id: SessionIdCookie = None) -> dict[str, bool]:
    if session_id:
        auth_config = _auth_config(request)
        backend = auth_config.backend(request.app.state.db)
        await backend.revoke_session(session_id)
    # Same path as it was set with, or the browser keeps a cookie it cannot match. Sessions issued
    # before path scoping were set at `/`; behind the launcher such a legacy root cookie would
    # survive a scoped delete and shadow the next sign-in until it expired, so delete at both
    # paths. Deleting is only ever an expiry `Set-Cookie` — clearing `/` cannot touch another
    # agent's scoped cookie, so this stays safe on a shared origin.
    scoped = cookie_path()
    response.delete_cookie(SESSION_COOKIE, path=scoped)
    if scoped != "/":
        response.delete_cookie(SESSION_COOKIE, path="/")
    return {"success": True}


@router.get("/user", response_model=UserResponse)
async def get_current_user(request: Request, session_id: SessionIdCookie = None) -> UserResponse:
    """Who the caller is — the one question the frontend asks before rendering anything.

    Honours the no-auth escape hatch for the same reason the provider chain does, and this route is
    where forgetting it actually hurt: ``SignInGate`` shows its sign-in screen whenever this 401s, so
    under the escape hatch the API accepted every request as the dev principal while the UI refused
    to show the app and offered a login that could not change the answer.

    Asks the *app* whether the hatch is installed rather than re-reading the environment. The chain
    is built once, at app build; an environment read here would answer a different question on a
    process where the variable changed afterwards — handing this route a dev user while every
    protected route 401s, which is the same broken screen inverted.

    Answered before the cookie check, not after: under the hatch there is no session to validate, and
    a "not authenticated" 401 is exactly the answer it exists to prevent.
    """
    if no_auth_installed(request.app):
        dev = dev_principal()
        return UserResponse(user_id=dev.user_id, username=dev.user_id, email=None, full_name=None, groups=[])

    if not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    auth_config = _auth_config(request)
    backend = auth_config.backend(request.app.state.db)
    auth_response = await backend.validate_session(session_id)

    if not auth_response.success or not auth_response.user:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    user: User = auth_response.user
    roles, disabled = await AuthSessionStore(request.app.state.db).get_user_access(user.user_id)
    if disabled:
        raise HTTPException(status_code=403, detail="User access is disabled")
    return UserResponse(
        user_id=user.user_id,
        username=user.username,
        email=user.email,
        full_name=user.full_name,
        groups=sorted(set(user.groups + roles)),
    )


@router.post("/embed-token", response_model=EmbedTokenResponse)
async def mint_embed_token_route(body: EmbedTokenRequest, request: Request) -> EmbedTokenResponse:
    """Server-to-server only: the *host's own backend* calls this with a shared secret
    (``Authorization: Bearer <EMBED_SIGNING_SECRET>``) to mint a token for a user it has already
    authenticated. Never called from a browser — the secret must never reach the widget/host page.
    """
    secret = embed_signing_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="Embed tokens are not configured on this server")

    auth_header = request.headers.get("authorization", "")
    expected = f"Bearer {secret}"
    if not hmac.compare_digest(auth_header.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid embed signing secret")

    tenant_key = body.tenant_key or body.user_id
    token = mint_embed_token(user_id=body.user_id, tenant_key=tenant_key, secret=secret)
    return EmbedTokenResponse(token=token, expires_in=15 * 60)
