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
from collections.abc import Sequence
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
    declared_roles,
    embed_signing_secret,
    validate_return_to,
)
from .credentials import (
    PASSWORD_PROVIDER,
    InvalidCredentialError,
    hash_password,
    user_id_for,
    validate_password,
    validate_username,
    verify_password,
)
from .embed_tokens import mint_embed_token
from .password import LoginAccepted, LoginRefused, PasswordAuthenticationBackend
from .session_store import AuthSessionStore
from .types import User

logger = logging.getLogger(__name__)

#: Set when ``GET /admin/users`` returned the front of the directory rather than all of it. Absent
#: means the listing is complete — a caller that ignores the header is wrong only when it is capped.
DIRECTORY_TRUNCATED_HEADER = "x-ragbits-directory-truncated"

#: The roles an operator may assign here, comma-separated, on ``GET /admin/users``. A header for the
#: same reason truncation is one: the body array *is* this route's wire contract, and the console
#: needs to know what to offer as checkboxes without a second round trip to ``/api/config``.
DIRECTORY_ROLES_HEADER = "x-ragbits-directory-roles"

#: The sign-in providers a user may be created against, comma-separated — every provider that could
#: later sign them in. Empty when the project serves none, which is also when creation is refused.
DIRECTORY_PROVIDERS_HEADER = "x-ragbits-directory-providers"


router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_COOKIE = "session_id"
COOKIE_MAX_AGE = 60 * 60 * 24  # 24 h

SessionIdCookie = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


def _auth_config(request: Request) -> AuthConfig:
    auth_config = getattr(request.app.state, "auth_config", None)
    if auth_config is None:
        raise HTTPException(status_code=503, detail="Auth is not configured on this server")
    return auth_config


def _password_backend(request: Request) -> PasswordAuthenticationBackend:
    """The local provider's backend, or 503 if this deployment did not ask for it.

    The throttle counters are the app's (published once, at startup) rather than the backend's:
    built fresh per request, as everything else here is, a rate limit would reset on every attempt.
    """
    throttles = getattr(request.app.state, "password_throttles", None)
    if throttles is None:
        raise HTTPException(status_code=503, detail="Password sign-in is not enabled on this server")
    return PasswordAuthenticationBackend(AuthSessionStore(request.app.state.db), throttles)


def _issue_session_cookie(response: Response, session_id: str) -> None:
    """Set the session cookie every way in shares — one function, so they cannot drift.

    A legacy root-scoped session is cleared first — the same rule `logout` applies, for the same
    reason, at the one moment a locked-out user can still reach.

    A cookie set at `/` before path scoping existed (or by an older deployment on this origin) is
    *not* replaced by the scoped one: they are two different cookies. Browsers send the more
    specific path first (RFC 6265 §5.4), so the stale `/` value arrives last and wins in every
    dict-based cookie parser, including Starlette's. The result is a sign-in that succeeds, issues
    a good cookie, and still 401s on the very next request — forever, since the only other thing
    that clears the stale cookie is a logout the user can never reach.
    """
    scoped = cookie_path()
    if scoped != "/":
        response.delete_cookie(SESSION_COOKIE, path="/")
    response.set_cookie(
        key=SESSION_COOKIE,
        value=session_id,
        httponly=True,
        secure=cookies_secure(),
        samesite="lax",
        max_age=COOKIE_MAX_AGE,
        # Scoped to this server's own path so agents proxied onto one origin by the launcher do
        # not overwrite each other's session (see `cookie_path`).
        path=scoped,
    )


def _client_address(request: Request) -> str | None:
    """The source address the per-IP throttle counts against.

    ``X-Forwarded-For`` is deliberately **not** read. Nothing here establishes that a proxy in front
    of this server is trusted, and an unauthenticated caller who can set that header can both evade
    their own limit (a fresh address per attempt) and lock out anyone else's (by claiming their
    address). An untrusted hint is worse than no hint: it turns the rate limit into a tool. The
    cost is that behind the launcher's proxy every request shares one address, which the per-address
    limit is sized for (see `throttle.ADDRESS_LIMIT`).
    """
    return request.client.host if request.client else None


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
    #: Set only for a local account an administrator provisioned whose holder has not yet chosen
    #: their own password. The SPA gates the app on it. Always ``False`` for every other provider,
    #: so a client can read it unconditionally.
    must_change_password: bool = False


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    user_id: str
    username: str
    must_change_password: bool


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class SetPasswordRequest(BaseModel):
    password: str
    #: Defaults to ``True``: a password an administrator chose is a password an administrator
    #: knows, so the account is not really the holder's until they have replaced it. An operator
    #: seeding a shared demo login can opt out explicitly.
    must_change_password: bool = True


class EmbedTokenRequest(BaseModel):
    user_id: str
    tenant_key: str | None = None


class EmbedTokenResponse(BaseModel):
    token: str
    expires_in: int


class AdminUserAccess(BaseModel):
    roles: list[str]
    disabled: bool = False


class AdminUserCreate(BaseModel):
    """Add a user from the console, for either kind of provider this server serves.

    The two halves are genuinely different acts, which is why one body carries both rather than
    pretending they are the same shape:

    - An **OAuth2** provider mints its own id at first sign-in and nobody can know it in advance, so
      only ``email``/``name`` are given and the row is *pre-created* under the address, to be adopted
      when its owner arrives.
    - The **password** provider has no such round trip. ``username``/``password`` create a complete,
      immediately usable account — there is nothing to wait for and nothing to adopt.

    Unused fields for the chosen provider are ignored rather than rejected, so a console that keeps
    both sets of inputs in one form does not have to clear the hidden half before submitting.
    """

    provider: str
    roles: list[str] = []
    #: OAuth2 providers only.
    email: str | None = None
    name: str | None = None
    #: The password provider only.
    username: str | None = None
    password: str | None = None
    #: Password provider only. Defaults to ``True`` for the reason `SetPasswordRequest` documents:
    #: a password an administrator chose is one an administrator knows.
    must_change_password: bool = True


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
    #: True while this row is a pre-created grant nobody has signed in against yet.
    pending: bool = False


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------


def _require_launcher(request: Request) -> None:
    """Authenticate the launcher's private project-administration channel."""
    require_launcher(request, SCOPE_ADMIN)


def _role_vocabulary(request: Request) -> tuple[str, ...]:
    """The roles this project declares, ``admin`` always among them.

    Read from the running config when there is one, and from the environment otherwise, because the
    admin routes serve a project whose sign-in is not configured too — its directory still lists and
    still edits.
    """
    auth_config = getattr(request.app.state, "auth_config", None)
    return auth_config.roles if auth_config is not None else declared_roles()


def _oauth_providers(request: Request) -> tuple[str, ...]:
    """The OAuth2 sign-in providers this project serves. Empty when none is configured."""
    auth_config = getattr(request.app.state, "auth_config", None)
    return (auth_config.provider.name,) if auth_config is not None else ()


def _password_enabled(request: Request) -> bool:
    """Whether this deployment asked for local password sign-in.

    Reads the same app-state flag :func:`_password_backend` gates on, so "the console offers it" and
    "the login route answers it" cannot disagree.
    """
    return getattr(request.app.state, "password_throttles", None) is not None


def _sign_in_providers(request: Request) -> tuple[str, ...]:
    """Every provider a user may be *created against* — which is exactly every provider that could
    later sign them in. Creating against anything else leaves an account nobody can reach."""
    return _oauth_providers(request) + ((PASSWORD_PROVIDER,) if _password_enabled(request) else ())


def _validated_roles(request: Request, roles: list[str], *, already_held: Sequence[str] = ()) -> list[str]:
    """The one place a role list is checked, so the create and update routes cannot drift apart.

    Beyond the size bounds, a role must be one the project declared — the check that turns a
    misspelled role from a silently-stored string into a 422 at the boundary. ``already_held``
    exempts roles a row *currently* carries: a project that assigned roles through this API before
    it declared any must stay editable, or an undeclared legacy role would make its user's admin
    toggle permanently un-saveable.
    """
    if len(roles) > 32 or any(not role or len(role) > 64 for role in roles):
        raise HTTPException(status_code=422, detail="Invalid roles")
    allowed = set(_role_vocabulary(request)) | set(already_held)
    unknown = sorted(set(roles) - allowed)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Undeclared roles: {', '.join(unknown)}")
    return sorted(set(roles))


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
    response.headers[DIRECTORY_ROLES_HEADER] = ",".join(_role_vocabulary(request))
    response.headers[DIRECTORY_PROVIDERS_HEADER] = ",".join(_sign_in_providers(request))
    return users


@router.patch("/admin/users/{user_id}", response_model=AdminUserResponse)
async def update_admin_user(user_id: str, body: AdminUserAccess, request: Request) -> dict:
    _require_launcher(request)
    store = AuthSessionStore(request.app.state.db)
    held, _ = await store.get_user_access(user_id)
    roles = _validated_roles(request, body.roles, already_held=held)
    updated = await store.update_user_access(user_id, roles=roles, disabled=body.disabled)
    if updated is None:
        raise HTTPException(status_code=404, detail="Unknown user")
    return updated


@router.put("/admin/users/{user_id}/password", status_code=204)
async def set_admin_user_password(user_id: str, body: SetPasswordRequest, request: Request) -> Response:
    """Provision (or reset) a local account's password. Launcher-scoped, like the rest of `/admin`.

    **Creates the user if there is none.** The alternative — 404 on an unknown id — makes the local
    provider unusable on its own: a password user has by definition never signed in, so no
    ``auth/users`` row exists until something writes one, and this is the only thing that can. A
    reset of an existing account goes through the same upsert, which preserves its ``roles`` and
    ``disabled`` — resetting a password does not restore access an operator revoked.

    ``user_id`` must be a well-formed local username. That is what keeps this route inside its own
    id space: without the check an administrator could aim it at ``google_1234…`` and staple a
    local password onto an OAuth2 identity, turning a directory row nobody can impersonate into one
    anybody holding this route can.

    204 rather than the credential row: there is nothing safe to echo back, and a body here would be
    the one response in the package shaped like a password record.
    """
    _require_launcher(request)
    try:
        username = validate_username(user_id)
        validate_password(body.password)
    except InvalidCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await AuthSessionStore(request.app.state.db).set_password(
        user_id_for(username),
        username=username,
        password_hash=await hash_password(body.password),
        must_change_password=body.must_change_password,
    )
    logger.info("Local password set for user '%s' (must_change=%s)", username, body.must_change_password)
    return Response(status_code=204)


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, request: Request, response: Response) -> LoginResponse:
    """Sign in with a local username and password, ending at the same session every provider issues.

    The three refusals are :mod:`rb2.auth.password`'s, mapped to the statuses a client can act on:
    401 means try again, 403 means stop and talk to an operator, 429 means wait. The 401 body is one
    fixed string for a wrong password, a missing account, and a malformed username alike — the
    backend already levels the timing, and a distinguishing message would give back exactly what
    that buys.
    """
    backend = _password_backend(request)
    outcome = await backend.authenticate(body.username, body.password, address=_client_address(request))
    match outcome:
        case LoginAccepted(user=user, session_id=session_id, must_change_password=must_change):
            _issue_session_cookie(response, session_id)
            return LoginResponse(user_id=user.user_id, username=user.username, must_change_password=must_change)
        case LoginRefused(reason="throttled"):
            raise HTTPException(status_code=429, detail="Too many failed sign-in attempts — try again later")
        case LoginRefused(reason="disabled"):
            raise HTTPException(status_code=403, detail="User access is disabled")
        case LoginRefused():
            raise HTTPException(status_code=401, detail="Invalid username or password")


@router.post("/password", status_code=204)
async def change_own_password(
    body: ChangePasswordRequest, request: Request, session_id: SessionIdCookie = None
) -> Response:
    """A signed-in local user replaces their own password.

    Re-verifies the current password even though the caller already holds a valid session: a session
    cookie proves the browser was signed in at some point, not that whoever is at the keyboard now
    knows the secret they are about to change. Without it, any momentary access to an unlocked
    session is a permanent account takeover.

    The current password is checked against the *stored* credential rather than anything on the
    session, so an administrator's reset between sign-in and this call takes effect immediately.

    The caller's own session deliberately survives — they stay signed in where they are. Their
    sessions on *other* devices do not get revoked, which they should; ``auth/sessions`` has no
    by-user index to find them with, and adding one is filed as a follow-up.
    """
    if not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    store = AuthSessionStore(request.app.state.db)
    session = await store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    if session.provider != PASSWORD_PROVIDER:
        # A Google-authenticated user has no local credential to change, and inventing one here
        # would let an OAuth2 session mint a password that then signs in without Google.
        raise HTTPException(status_code=409, detail="This account does not use a local password")

    try:
        validate_password(body.new_password)
    except InvalidCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    credential = await store.get_credential(session.user.user_id)
    if credential is None:
        raise HTTPException(status_code=404, detail="No local credential for this account")
    matched, _ = await verify_password(credential.password_hash, body.current_password)
    if not matched:
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    if not await store.replace_password(session.user.user_id, password_hash=await hash_password(body.new_password)):
        # The row vanished between the read above and this write — the account was removed
        # mid-request. Do not recreate it.
        raise HTTPException(status_code=404, detail="No local credential for this account")
    logger.info("Local password changed by user '%s'", session.user.user_id)
    return Response(status_code=204)


@router.post("/admin/users", response_model=AdminUserResponse, status_code=201)
async def create_admin_user(body: AdminUserCreate, request: Request) -> dict:
    """Add a user to this project's directory, with roles, from the console.

    Two shapes behind one route, because "add a user" is one operator intent:

    - ``provider="password"`` writes a complete local account — profile, secret and roles in one
      transaction — that can sign in immediately.
    - an OAuth2 provider writes a *pending* row keyed by address, adopted with its roles by the
      first sign-in from it.

    Either way the provider must be one this project actually serves, checked before anything is
    written: an account against a provider that cannot sign anyone in is a row nobody can ever
    reach, and for the OAuth2 half a grant nothing will ever adopt.
    """
    _require_launcher(request)
    providers = _sign_in_providers(request)
    if body.provider not in providers:
        served = ", ".join(providers) if providers else "none"
        raise HTTPException(
            status_code=422, detail=f"Unsupported provider: {body.provider} (this project serves: {served})"
        )
    roles = _validated_roles(request, body.roles)
    store = AuthSessionStore(request.app.state.db)

    if body.provider == PASSWORD_PROVIDER:
        return await _create_local_user(store, body, roles)
    return await _create_pending_user(store, body, roles)


async def _create_local_user(store: AuthSessionStore, body: AdminUserCreate, roles: list[str]) -> dict:
    """A complete local account: username, secret and roles, usable the moment this returns."""
    try:
        username = validate_username(body.username or "")
        validate_password(body.password or "")
    except InvalidCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    created = await store.create_local_user(
        user_id_for(username),
        username=username,
        password_hash=await hash_password(body.password or ""),
        roles=roles,
        must_change_password=body.must_change_password,
    )
    if created is None:
        # Refused rather than reset. `set_password` is the route that overwrites an existing
        # secret, and it says so; "add a user" quietly resetting someone's password would be the
        # worst kind of surprise on this surface.
        raise HTTPException(status_code=409, detail="That username is already taken")
    logger.info("Local account '%s' created from the console (roles=%d)", username, len(roles))
    return created


async def _create_pending_user(store: AuthSessionStore, body: AdminUserCreate, roles: list[str]) -> dict:
    """A grant held against an address until its owner first signs in."""
    email = (body.email or "").strip()
    name = (body.name or "").strip()
    if not email or "@" not in email or len(email) > 320:
        raise HTTPException(status_code=422, detail="Invalid email")
    if not name or len(name) > 200:
        raise HTTPException(status_code=422, detail="Invalid name")

    created = await store.create_pending_user(email=email, name=name, roles=roles, provider=body.provider)
    if created is None:
        raise HTTPException(status_code=409, detail="That address is already in the directory")
    return created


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
    _issue_session_cookie(redirect, auth_response.session_id)
    return redirect


@router.post("/logout")
async def logout(request: Request, response: Response, session_id: SessionIdCookie = None) -> dict[str, bool]:
    # Deletes the row directly rather than through the OAuth2 backend. Ending a session is not
    # Google's business — the row is the same one every provider writes — and going through a
    # backend that only exists when a Google client is configured meant a password-only server
    # answered 503 here: signed in, with no way to sign out.
    if session_id:
        await AuthSessionStore(request.app.state.db).delete_session(session_id)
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

    # Read straight from `auth/sessions`, for the reason `logout` and `SessionCookieProvider`
    # give: the session row belongs to no one provider, and resolving it through the OAuth2
    # backend made this route 503 on a server whose users sign in with a local password.
    store = AuthSessionStore(request.app.state.db)
    session = await store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    user: User = session.user
    roles, disabled = await store.get_user_access(user.user_id)
    if disabled:
        raise HTTPException(status_code=403, detail="User access is disabled")
    # One extra point read, and only for local accounts — every other provider's users have no
    # credential row to consult and are not gated on one.
    must_change = False
    if user.metadata.get("provider") == PASSWORD_PROVIDER:
        credential = await store.get_credential(user.user_id)
        must_change = credential is not None and credential.must_change_password
    return UserResponse(
        user_id=user.user_id,
        username=user.username,
        email=user.email,
        full_name=user.full_name,
        groups=sorted(set(user.groups + roles)),
        must_change_password=must_change,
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
