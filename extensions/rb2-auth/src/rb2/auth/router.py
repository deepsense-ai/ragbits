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

import base64
import hashlib
import hmac
import logging
import secrets
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Cookie, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict
from rb2.serve.identity import dev_principal, no_auth_installed
from rb2.serve.launcher import SCOPE_ADMIN, require_launcher
from rb2.serve.limits import enforce_cap

from .config import (
    base_url,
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
    mask_email,
    normalize_email,
    validate_password,
    validate_username,
    verify_password,
)
from .embed_tokens import mint_embed_token
from .password import LoginAccepted, LoginRefused
from .registry import (
    CredentialsProvider,
    RedirectProvider,
    SignInCompleted,
    SignInFailed,
    SignInUnavailableError,
    registry_of,
)
from .session_store import AddressSuperseded, AuthSessionStore, session_store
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
#: The account administration the launcher couriers to (`/api/auth/admin/*`), apart from the
#: browser sign-in above: an application that resolves its own principals mounts only this one.
admin_router = APIRouter(prefix="/api/auth/admin", tags=["auth"])

SESSION_COOKIE = "session_id"
COOKIE_MAX_AGE = 60 * 60 * 24  # 24 h

SessionIdCookie = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


def _credentials_provider(request: Request, name: str | None) -> CredentialsProvider:
    """The provider that verifies the secret this login carries, or the refusal that names why not.

    The provider instance is the app's (built once, at startup) rather than this request's, because
    it owns the failed-login windows: rebuilt per attempt, as everything else here is, a rate limit
    would reset on every attempt and never limit anything.

    ``name`` is the body's optional ``provider``. Omitting it resolves only while the answer is
    unambiguous — exactly one credentials provider is registered, which is every deployment that
    exists today. With two it is a 400 rather than a pick: resolving to the first would make the
    login route's *directory* a function of the order an app author wrote ``auth(providers=[...])``
    in, and that is a mistake nothing reports — no error, no log line, just a password checked
    against the wrong provider (ADR 0053).

    The statuses mirror :func:`_redirect_provider` deliberately, for the reason it records: an
    unknown name is a 404, and a name that *is* served but by the wrong kind of provider is a 400,
    because telling a caller the provider does not exist moments after ``/api/config`` said it does
    is the more confusing lie.
    """
    registry = registry_of(request.app)
    providers = registry.credentials_providers()
    if not providers:
        raise HTTPException(status_code=503, detail="Password sign-in is not enabled on this server")

    if name is None:
        if len(providers) > 1:
            offered = ", ".join(provider.name for provider in providers)
            raise HTTPException(
                status_code=400,
                detail=f"Several sign-in providers take a password ({offered}) — name one in 'provider'",
            )
        return providers[0]

    provider = registry.by_name(name)
    if provider is None:
        raise HTTPException(status_code=404, detail=f"Unknown sign-in provider: {name}")
    if provider.kind != "credentials":
        raise HTTPException(status_code=400, detail=f"Sign-in provider '{name}' does not use a password flow")
    return provider  # type: ignore[return-value]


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


class ProviderDescription(BaseModel):
    """One sign-in provider as a client that has not signed in yet sees it."""

    name: str
    display_name: str
    #: ``redirect`` (send the browser to ``/authorize/{name}``) or ``credentials`` (post to
    #: ``/login``). What a client renders follows from this, not from the name.
    kind: str


class AuthorizeResponse(BaseModel):
    authorize_url: str
    state: str


class UserResponse(BaseModel):
    # Open to the fields an app's `user_model` declares beyond `User`'s own: the frontend that asked
    # for them by declaring them reads them here. `metadata` is not one of them and stays private.
    model_config = ConfigDict(extra="allow")

    user_id: str
    username: str
    email: str | None
    full_name: str | None
    groups: list[str]
    #: Set only for a local account an administrator provisioned whose holder has not yet chosen
    #: their own password. The SPA gates the app on it. Always ``False`` for every other provider,
    #: so a client can read it unconditionally.
    must_change_password: bool = False


def _declared_extras(user: User) -> dict[str, Any]:
    """The fields the application's user model publishes (``User.public_fields``), with their values."""
    return {name: getattr(user, name) for name in type(user).public_fields if name not in User.model_fields}


class LogoutResponse(BaseModel):
    success: bool
    #: Where the browser must go to end the session at the issuer too, when it keeps one. Omitted
    #: entirely when there is nothing further to do.
    sign_out_url: str | None = None


class LoginRequest(BaseModel):
    username: str
    password: str
    #: Which credentials provider holds this secret, by ``name`` as ``/api/config`` publishes it.
    #: Optional, and omitting it is the documented shape while a project serves exactly one — the
    #: only configuration that exists today. It stops being optional the moment there are two, where
    #: an omission is a 400 rather than a silent pick (ADR 0053).
    provider: str | None = None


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


def _sign_in_providers(request: Request) -> tuple[str, ...]:
    """Every provider a user may be *created against* — which is exactly every provider that could
    later sign them in. Creating against anything else leaves an account nobody can reach.

    One registry read, so "the console offers it", "the login route answers it" and "the header
    advertises it" cannot disagree — they used to be three derivations of the same pair of
    app-state sentinels.
    """
    return registry_of(request.app).names()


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


@admin_router.get("/users", response_model=list[AdminUserResponse])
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


@admin_router.patch("/users/{user_id}", response_model=AdminUserResponse)
async def update_admin_user(user_id: str, body: AdminUserAccess, request: Request) -> dict:
    _require_launcher(request)
    store = AuthSessionStore(request.app.state.db)
    held, _ = await store.get_user_access(user_id)
    roles = _validated_roles(request, body.roles, already_held=held)
    updated = await store.update_user_access(user_id, roles=roles, disabled=body.disabled)
    if updated is None:
        raise HTTPException(status_code=404, detail="Unknown user")
    return updated


@admin_router.delete("/users/{user_id}", response_model=AdminUserResponse)
async def delete_admin_user(user_id: str, request: Request) -> dict:
    """Remove an account from this project's directory.

    "This project no longer admits them": the account, its addresses, the identities that proved
    it, the password and every live session. A revocation an operator can also express by disabling
    the account — the difference is that a disabled account is still theirs to re-enable, while a
    deleted one is gone and its addresses are free again (ADR 0147).

    **Their history is not touched.** Conversations, turns and spend are the project's operational
    record and name the account by an id that outlives it; erasing what somebody did is a separate
    operation under its own contract (ADR 0063). Deleting from a user list must not imply it.
    """
    _require_launcher(request)
    deleted = await AuthSessionStore(request.app.state.db).delete_user(user_id)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Unknown user")
    logger.info("Account '%s' deleted from the project directory", user_id)
    return deleted


@admin_router.delete("/addresses/{address}", status_code=200)
async def release_admin_address(address: str, request: Request) -> dict:
    """Detach an address from the account holding it — the recycled-address answer (ADR 0071).

    A release, never a transfer. The address becomes free, so the next verified sign-in under it
    opens an account of its own; the previous holder keeps their history, their other addresses and
    every identity linked to them. This is the one lever an administrator has when an issuer has
    genuinely given someone else's address to a new person, and it is deliberately separate from
    role changes — the old shape rode along on a role update and unlinked identities as a side
    effect, which made "fix a mistaken lock" and "hand over an address" the same button.
    """
    _require_launcher(request)
    released = await AuthSessionStore(request.app.state.db).release_address(address)
    if released is None:
        raise HTTPException(status_code=404, detail="No account holds that address")
    logger.info("Address %s released from account '%s'", mask_email(address), released)
    return {"address": normalize_email(address), "released_from": released}


@admin_router.put("/users/{user_id}/password", status_code=204)
async def set_admin_user_password(user_id: str, body: SetPasswordRequest, request: Request) -> Response:
    """Provision (or reset) a local account's password. Launcher-scoped, like the rest of `/admin`.

    **Creates the user if there is none.** The alternative — 404 on an unknown id — makes the local
    provider unusable on its own: a password user has by definition never signed in, so no
    ``auth/users`` row exists until something writes one, and this is the only thing that can. A
    reset of an existing account goes through the same upsert, which preserves its ``roles`` and
    ``disabled`` — resetting a password does not restore access an operator revoked.

    ``user_id`` is an *address* here, not an account id — this route provisions a password for an
    address, and normalizes it the one way every other path does
    (:func:`~rb2.auth.credentials.normalize_email`), which is what keeps it landing on the row a
    sign-in would reach rather than minting a near-miss beside it — ``Ada@Example.com `` and
    ``ada@example.com`` are one account, and ``ada`` is not an account at all.

    Attaching a password to an account a redirect provider also reaches is the *intended* shape,
    not the danger it was under provider-scoped ids: one person, one account, several ways in. The
    one thing this route still refuses outright is an address another account left behind — its
    previous holder still owns it, and stapling a credential on would reopen an address they have
    moved away from (409, :class:`~rb2.auth.session_store.AddressSuperseded`).

    204 rather than the credential row: there is nothing safe to echo back, and a body here would be
    the one response in the package shaped like a password record.
    """
    _require_launcher(request)
    store = AuthSessionStore(request.app.state.db)
    # The console holds account ids (they are what `list_users` returns), while provisioning a
    # brand-new account can only name an address — nobody can know an id that has not been
    # allocated yet. So this segment is whichever of the two it turns out to be: an id we already
    # hold names its own account, and anything else has to be a well-formed address.
    known = await store.get_account(user_id)
    address = known.get("email") if known is not None else user_id
    try:
        username = validate_username(address or "")
        validate_password(body.password)
    except InvalidCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        await store.set_password(
            username,
            username=username,
            password_hash=await hash_password(body.password),
            must_change_password=body.must_change_password,
        )
    except AddressSuperseded as exc:
        # The address was left behind by another account and still belongs to it (ADR 0071):
        # provisioning onto it would hand a new holder the old one. Release it first.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # Masked, like every other address this package logs: the agent's log file is served by the
    # console to any authenticated role, so a full address here is a directory entry anyone can read.
    logger.info("Local password set for %s (must_change=%s)", mask_email(username), body.must_change_password)
    return Response(status_code=204)


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, request: Request, response: Response) -> LoginResponse:
    """Sign in with a local username and password, ending at the same session every provider issues.

    The three refusals are :mod:`rb2.auth.password`'s, mapped to the statuses a client can act on:
    401 means try again, 403 means stop and talk to an operator, 429 means wait. The 401 body is one
    fixed string for a wrong password, a missing account, and a malformed username alike — the
    backend already levels the timing, and a distinguishing message would give back exactly what
    that buys.

    ``provider`` names which credentials provider to ask; :func:`_credentials_provider` answers what
    an omission means and refuses ahead of any hashing, so a request that cannot be resolved costs
    nothing and touches nobody's throttle.
    """
    provider = _credentials_provider(request, body.provider)
    outcome = await provider.authenticate(
        request.app.state.db,
        username=body.username,
        password=body.password,
        address=_client_address(request),
    )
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
        case other:
            # Off-contract, for the reason the redirect callback records — and here the fallthrough
            # would be worse: a `None` where a `LoginResponse` is declared reads as a *successful*
            # sign-in to anything that only checks the status code.
            logger.error("Credentials provider '%s' returned %r from authenticate()", provider.name, type(other))
            raise HTTPException(status_code=500, detail="Sign-in failed")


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
    store = session_store(request.app)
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
    logger.info("Local password changed by account '%s'", session.user.user_id)
    return Response(status_code=204)


@admin_router.post("/users", response_model=AdminUserResponse, status_code=201)
async def create_admin_user(body: AdminUserCreate, request: Request) -> dict:
    """Add a user to this project's directory, with roles, from the console.

    Two shapes behind one route, because "add a user" is one operator intent, and which one applies
    follows from the provider's ``kind`` rather than from its name:

    - a ``credentials`` provider writes a complete local account — profile, secret and roles in one
      transaction — that can sign in immediately.
    - a ``redirect`` provider writes a *pending* row keyed by address, adopted with its roles by the
      first sign-in from it.

    Either way the provider must be one this project actually serves, checked before anything is
    written: an account against a provider that cannot sign anyone in is a row nobody can ever
    reach, and for the redirect half a grant nothing will ever adopt.
    """
    _require_launcher(request)
    provider = registry_of(request.app).by_name(body.provider)
    if provider is None:
        served = ", ".join(_sign_in_providers(request)) or "none"
        raise HTTPException(
            status_code=422, detail=f"Unsupported provider: {body.provider} (this project serves: {served})"
        )
    roles = _validated_roles(request, body.roles)
    store = AuthSessionStore(request.app.state.db)

    if provider.kind == "credentials":
        return await _create_local_user(store, body, roles)
    return await _create_pending_user(store, body, roles)


async def _create_local_user(store: AuthSessionStore, body: AdminUserCreate, roles: list[str]) -> dict:
    """A complete local account: address, secret and roles, usable the moment this returns.

    The login is an email under ADR 0069, so this account is the same row a later Google or OIDC
    sign-in for that address will resolve to. A row an operator already pre-created for the address
    is adopted rather than refused — it is the same person, now being given a password.
    """
    try:
        username = validate_username(body.username or "")
        validate_password(body.password or "")
    except InvalidCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    created = await store.create_local_user(
        username,
        username=username,
        password_hash=await hash_password(body.password or ""),
        roles=roles,
        must_change_password=body.must_change_password,
    )
    if created is None:
        # Refused rather than reset. `set_password` is the route that overwrites an existing
        # secret, and it says so; "add a user" quietly resetting someone's password would be the
        # worst kind of surprise on this surface.
        raise HTTPException(status_code=409, detail="That address already has an account")
    logger.info("Local account created from the console for %s (roles=%d)", mask_email(username), len(roles))
    return created


async def _create_pending_user(store: AuthSessionStore, body: AdminUserCreate, roles: list[str]) -> dict:
    """A grant held against an address until its owner first signs in."""
    name = (body.name or "").strip()
    # The same validation a credential address goes through, not a looser one. A pending row is
    # keyed by the normalized address (ADR 0069), so anything this accepts that a sign-in would
    # normalize differently — or reject outright — is a grant nobody can ever claim: `ada@localhost`
    # and `Ada@Example.com ` both wrote rows no first sign-in matched.
    try:
        email = validate_username(body.email or "")
    except InvalidCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not name or len(name) > 200:
        raise HTTPException(status_code=422, detail="Invalid name")

    created = await store.create_pending_user(email=email, name=name, roles=roles)
    if created is None:
        raise HTTPException(status_code=409, detail="That address is already in the directory")
    return created


def _redirect_provider(request: Request, name: str) -> RedirectProvider:
    """The redirect provider called ``name``, or the refusal that names why not.

    Three distinct answers, because a client can act on each differently: 503 when this server
    serves no sign-in at all (it may once it is configured — the answer `/authorize/google` has
    always given on an unconfigured server), 404 when the name is not one of the providers it does
    serve, and 400 when the name *is* served but by a credentials provider, which has no authorize
    URL to give. Folding the last into a 404 would tell a caller the password provider does not
    exist, moments after `/api/config` told them it does.
    """
    registry = registry_of(request.app)
    if not registry:
        raise HTTPException(status_code=503, detail="Auth is not configured on this server")
    provider = registry.by_name(name)
    if provider is None:
        raise HTTPException(status_code=404, detail=f"Unknown sign-in provider: {name}")
    if provider.kind != "redirect":
        raise HTTPException(status_code=400, detail=f"Sign-in provider '{name}' does not use a redirect flow")
    return provider  # type: ignore[return-value]


@router.get("/providers", response_model=list[ProviderDescription])
async def providers(request: Request) -> list[dict[str, str]]:
    """Every way to sign in to this server, in the order it offers them.

    Unauthenticated, necessarily: it is what a caller reads *before* signing in. It discloses
    nothing new — the same list is in `/api/config`, which any anonymous browser may fetch.

    This exists because `/api/config` is the **web channel's** route, not this package's. A server
    that installs sign-in without the chat SPA — a headless API, a native client, someone else's
    frontend — serves every route below and, without this one, no way to learn which providers they
    answer for. That was survivable while the names were a closed set (`google`, `password`) a
    client could hard-code; it stopped being survivable when a generic OIDC issuer arrived, because
    an operator names that one (`OIDC_NAME`) and nobody can guess it. The alternative — probing
    `/authorize/{guess}` for a 404 — is not an API.

    One `registry.descriptions()` call, the same one `/api/config` and the console's create-user
    validation make, so a fourth publication of this fact cannot disagree with the other three.

    An empty list is a real answer, not a 503: this server signs nobody in, and a client that
    renders nothing is correct. The 503 belongs to `/authorize/{provider}`, where a caller asked to
    *do* something that cannot be done.
    """
    return registry_of(request.app).descriptions()


def _own_home() -> str:
    """Where this server lives, for a sign-in bounce with nowhere better to go.

    Not ``"/"``. Every agent behind the launcher is served under ``…/{agent}/`` on an origin it
    shares with the launcher's own console, so a bare ``"/"`` sends the person out of the agent
    they were signing in to and onto the console — which, now that the console requires its own
    sign-in (ADR 0067), shows them an administrator login screen and makes a successful sign-in
    look like a failed one aimed at the wrong system. ``cookie_path()`` already derives this
    server's own path from ``BASE_URL`` for exactly the same "we do not own this origin" reason.
    """
    path = cookie_path()
    return path if path.endswith("/") else f"{path}/"


@router.get("/authorize/{provider}", response_model=AuthorizeResponse)
async def authorize(
    request: Request, response: Response, provider: str, return_to: str | None = None
) -> AuthorizeResponse:
    """Start a redirect sign-in: the issuer's authorization URL and the CSRF state that pairs with it.

    ``/authorize/google`` is this route — the name is a path parameter now, not a second endpoint,
    so every deployment's existing Google URL keeps resolving unchanged. The parameter is spelled
    ``{provider}`` to match ragbits v1's own shape exactly (see ``V1_SERVER_ROUTES`` in
    ``rb2.adapters.ragbits.routes``), so a client generated against either contract fits both.

    The state is minted **here**, not by the provider, and persisted immediately after the URL is
    built. Generating it, storing it and consuming it exactly once are the same three steps for
    every redirect provider and they are what stops the callback being forged, so they belong to one
    caller rather than to each provider's good intentions.

    ``return_to`` (typically the frontend page that initiated login) is vetted by
    ``validate_return_to`` before being stored — an unrecognized origin is silently dropped, not
    trusted, so the callback can't be turned into an open redirect.
    """
    redirect_provider = _redirect_provider(request, provider)
    # Before anything is minted or written. This route is the one unauthenticated write in the
    # server — every call parks an `oauth_states` row that only the hourly sweep removes — so its
    # cap is counted per source address, the only thing a caller who has not signed in yet has
    # (ADR 0058). Reusing `_client_address` is what keeps it from becoming a weapon: a forwarded
    # header would let a stranger spend somebody else's window, which is exactly the shape ADR 0053
    # rules out for the login throttle. And like that throttle (`LoginThrottles.blocked`), no
    # address means no counting: a synthetic shared key would pool every address-less caller into
    # one window with a collective lockout, a worse failure than an uncounted mint the hourly
    # sweep already bounds.
    address = _client_address(request)
    if address is not None:
        enforce_cap(
            registry_of(request.app).sign_in_starts,
            address,
            detail="too many sign-in attempts recently; try again later",
        )
    db = request.app.state.db
    state = secrets.token_urlsafe(32)
    # PKCE (RFC 7636) is minted here for the same reason the state is: the verifier is a secret that
    # must be generated, stored and presented exactly once by one caller, and a provider that minted
    # its own would be a provider that could get it wrong on its own. The browser only ever sees the
    # S256 hash; the verifier stays server-side beside the state, which is what makes an intercepted
    # authorization code useless to whoever intercepted it.
    code_verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest()).rstrip(b"=")
    # The OIDC nonce (Core §3.1.2.1), minted here for the third time for the same reason as the
    # other two: it is generated, stored and compared exactly once, and one caller doing all three
    # is what stops a provider getting one of the steps wrong on its own. Unlike the verifier it
    # travels in the clear — what makes it binding is that this copy never leaves the server.
    nonce = secrets.token_urlsafe(32)
    try:
        authorize_url = await redirect_provider.start(
            db, state=state, code_challenge=challenge.decode("ascii"), nonce=nonce
        )
    except SignInUnavailableError as exc:
        # An upstream this server depends on and does not control — an OIDC issuer that will not
        # answer its discovery request. 502 rather than 500 or 503: the request was fine, the
        # gateway behind it was not, and the next attempt may well work. The state is not saved,
        # so nothing is left half-started.
        logger.warning("Sign-in provider '%s' is unavailable: %s", provider, exc)
        raise HTTPException(status_code=502, detail=f"Sign-in provider '{provider}' is unavailable") from exc
    await AuthSessionStore(db).save_oauth_state(
        state, return_to=validate_return_to(return_to), code_verifier=code_verifier, nonce=nonce
    )
    # Bind this flow and its provider to the browser, not merely to a server-side row.
    # A browser has one pending flow per agent; starting another replaces the first.
    response.set_cookie(
        "rb2.oauth_state",
        hashlib.sha256(f"{provider}:{state}".encode()).hexdigest(),
        httponly=True,
        secure=cookies_secure(),
        samesite="lax",
        path=cookie_path(),
        max_age=600,
    )
    return AuthorizeResponse(authorize_url=authorize_url, state=state)


@router.get("/callback/{provider}")
async def callback(
    request: Request,
    provider: str,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Complete a redirect sign-in: validate the state, redeem the code, set the cookie, bounce back.

    ``/callback/google`` is this route, for the reason :func:`authorize` records — and it matters
    more here, because that exact string is registered in every deployment's OAuth2 client config
    and is not ours to change.

    ``code``/``state`` are optional because a denied-consent (or otherwise failed) authorization
    redirects with ``error=...`` and no ``code`` at all (RFC 6749 §4.1.2.1) — that's handled the
    same as any other failed auth attempt (a clean bounce to :func:`_own_home`), never a 422. That check comes
    first, before the provider is even resolved, so a user who clicked "cancel" lands somewhere
    sensible rather than on an error page about a provider name they never typed.
    """
    if error or not code or not state:
        logger.warning("OAuth2 callback for '%s' failed before code exchange (error=%s)", provider, error)
        return RedirectResponse(url=_own_home(), status_code=302)

    redirect_provider = _redirect_provider(request, provider)
    expected = hashlib.sha256(f"{provider}:{state}".encode()).hexdigest()
    binding = request.cookies.get("rb2.oauth_state", "")
    if not secrets.compare_digest(binding.encode(), expected.encode()):
        # Refuse before consuming state: another browser must not burn a legitimate flow.
        raise HTTPException(status_code=400, detail="OAuth2 state does not belong to this browser")
    db = request.app.state.db
    consumed = await AuthSessionStore(db).consume_oauth_state(state)
    if not consumed.valid:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth2 state")
    return_to = consumed.return_to

    try:
        outcome = await redirect_provider.complete(
            db, code=code, code_verifier=consumed.code_verifier, nonce=consumed.nonce
        )
    except SignInUnavailableError as exc:
        # Same upstream, the other half of the flow. The state was already consumed, so this
        # callback cannot be retried — the user starts again, which is what a 502 tells them.
        logger.warning("Sign-in provider '%s' is unavailable: %s", provider, exc)
        raise HTTPException(status_code=502, detail=f"Sign-in provider '{provider}' is unavailable") from exc

    match outcome:
        case SignInCompleted(session_id=session_id):
            redirect = RedirectResponse(url=return_to or _own_home(), status_code=302)
            _issue_session_cookie(redirect, session_id)
            redirect.delete_cookie("rb2.oauth_state", path=cookie_path())
            return redirect
        case SignInFailed(reason="refused", status_code=status_code, message=message):
            # The application's answer (its factory raised `SignInRefused`): its status, its words.
            raise HTTPException(status_code=status_code or 403, detail=message or "Sign-in refused")
        case SignInFailed(reason="exchange", message=message):
            # The issuer would not trade the code for a token: the request was bad.
            raise HTTPException(status_code=400, detail=message or "Failed to exchange authorization code")
        case SignInFailed(message=message):
            # It did, and the caller still could not be resolved to a user: the request was fine.
            raise HTTPException(status_code=401, detail=message or "Authentication failed")
        case other:
            # A provider that answered off-contract. Named here because falling out of the match
            # would return `None` from a route declared to return a redirect, and the resulting
            # response-validation error says nothing about which provider broke its promise.
            logger.error("Sign-in provider '%s' returned %r from complete()", provider, type(other))
            raise HTTPException(status_code=500, detail="Sign-in failed")


@router.post("/logout", response_model=LogoutResponse, response_model_exclude_none=True)
async def logout(request: Request, response: Response, session_id: SessionIdCookie = None) -> LogoutResponse:
    """End the session here, and say where to end it at the issuer when there is one (ADR 0051).

    Deletes the row directly rather than through the OAuth2 backend. Ending a session is not
    Google's business — the row is the same one every provider writes — and going through a
    backend that only exists when a Google client is configured meant a password-only server
    answered 503 here: signed in, with no way to sign out.

    ``sign_out_url`` is *returned*, not redirected to: this route is called with ``fetch``, where a
    302 is followed invisibly by the browser and never reaches the page, so the navigation has to be
    the caller's. Omitted rather than null for a provider that keeps no session upstream, so a
    client can test presence.
    """
    sign_out_url: str | None = None
    if session_id:
        store = session_store(request.app)
        # Read before the delete: the row is the only thing that records which provider issued this
        # session, and afterwards there is nothing left to ask.
        session = await store.get_session(session_id)
        if session is not None:
            provider = registry_of(request.app).by_name(session.provider)
            builder = getattr(provider, "sign_out_url", None)
            if builder is not None:
                # `base_url()`, never the caller's `Referer`: this URL must already be registered at
                # the issuer, and one taken from the request would be an open redirect through the
                # issuer's own allowlist.
                sign_out_url = await builder(return_to=base_url())
        await store.delete_session(session_id)
    # Same path as it was set with, or the browser keeps a cookie it cannot match. Sessions issued
    # before path scoping were set at `/`; behind the launcher such a legacy root cookie would
    # survive a scoped delete and shadow the next sign-in until it expired, so delete at both
    # paths. Deleting is only ever an expiry `Set-Cookie` — clearing `/` cannot touch another
    # agent's scoped cookie, so this stays safe on a shared origin.
    scoped = cookie_path()
    response.delete_cookie(SESSION_COOKIE, path=scoped)
    if scoped != "/":
        response.delete_cookie(SESSION_COOKIE, path="/")
    return LogoutResponse(success=True, sign_out_url=sign_out_url)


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
    store = session_store(request.app)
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
        **_declared_extras(user),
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
