"""The launcher-only project user directory and access administration.

Browser sign-in, sign-out and password changes are served by the launcher (ADR 0195).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from rb2.ext.http import SCOPE_ADMIN, database, require_launcher

from .config import (
    declared_roles,
)
from .credentials import (
    InvalidCredentialError,
    hash_password,
    mask_email,
    normalize_email,
    validate_password,
    validate_username,
)
from .registry import (
    registry_of,
)
from .session_store import (
    MAX_LINK_GRANT_AGE,
    AddressSuperseded,
    AuthSessionStore,
    IdentityLinkRefused,
    LinkTargetMissing,
)
from .state import auth_state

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


#: The account administration the launcher couriers to (`/api/auth/admin/*`), apart from the
#: launcher browser sign-in: the application only mounts the directory and login hook.
admin_router = APIRouter(prefix="/api/auth/admin", tags=["auth"])

# ------------------------------------------------------------------
# Response models
# ------------------------------------------------------------------


class SetPasswordRequest(BaseModel):
    password: str
    #: Defaults to ``True``: a password an administrator chose is a password an administrator
    #: knows, so the account is not really the holder's until they have replaced it. An operator
    #: seeding a shared demo login can opt out explicitly.
    must_change_password: bool = True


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
    #: ``person``, or ``service_account`` for a service account (ADR 0220) — nobody's sign-in.
    kind: str = "person"
    #: How a service account came to exist (ADR 0223); ``None`` on a person.
    origin: str | None = None
    origin_source: str | None = None
    #: Roles a sign-in provider's group mapping derived and that have not lapsed (ADR 0237) — held on
    #: top of ``roles``, never written into it.
    group_roles: list[str] = []


class IdentityRef(BaseModel):
    """One linked identity, named in a body: a subject may carry characters a path segment may not."""

    provider: str = Field(min_length=1, max_length=64)
    subject: str = Field(min_length=1, max_length=512)


class IdentityLink(IdentityRef):
    #: The issuer to pin the subject to, when the operator knows it; otherwise its next sign-in does.
    issuer: str | None = Field(default=None, max_length=2048)
    #: Who decided, as the launcher names its operator. Recorded, never checked.
    linked_by: str | None = Field(default=None, max_length=320)


class IdentityResponse(BaseModel):
    provider: str
    subject: str
    issuer: str | None = None
    email: str | None = None
    method: str | None = None
    linked_by: str | None = None
    linked_at: datetime | None = None


class LinkGrantRef(BaseModel):
    provider: str = Field(min_length=1, max_length=64)
    address: str = Field(min_length=3, max_length=320)


class LinkGrantCreate(LinkGrantRef):
    expires_in_hours: int = Field(default=7 * 24, ge=1, le=MAX_LINK_GRANT_AGE.days * 24)
    created_by: str | None = Field(default=None, max_length=320)


class LinkGrantResponse(BaseModel):
    provider: str
    address: str
    user_id: str
    created_by: str | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None


class AccountIdentitiesResponse(BaseModel):
    identities: list[IdentityResponse]
    link_grants: list[LinkGrantResponse]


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
    state = auth_state(request)
    return state.config.roles if state is not None and state.config is not None else declared_roles()


def _sign_in_providers(request: Request) -> tuple[str, ...]:
    """Every provider a user may be *created against* — which is exactly every provider that could
    later sign them in. Creating against anything else leaves an account nobody can reach.

    One registry read, so "the console offers it", "the login route answers it" and "the header
    advertises it" cannot disagree — they used to be three derivations of the same pair of
    app-state sentinels.
    """
    return registry_of(request).names()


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
    users, truncated = await AuthSessionStore(database(request)).list_users()
    if truncated:
        response.headers[DIRECTORY_TRUNCATED_HEADER] = "true"
    response.headers[DIRECTORY_ROLES_HEADER] = ",".join(_role_vocabulary(request))
    response.headers[DIRECTORY_PROVIDERS_HEADER] = ",".join(_sign_in_providers(request))
    return users


@admin_router.patch("/users/{user_id}", response_model=AdminUserResponse)
async def update_admin_user(user_id: str, body: AdminUserAccess, request: Request) -> dict:
    _require_launcher(request)
    store = AuthSessionStore(database(request))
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
    deleted = await AuthSessionStore(database(request)).delete_user(user_id)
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
    released = await AuthSessionStore(database(request)).release_address(address)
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
    store = AuthSessionStore(database(request))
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
    provider = registry_of(request).by_name(body.provider)
    if provider is None:
        served = ", ".join(_sign_in_providers(request)) or "none"
        raise HTTPException(
            status_code=422, detail=f"Unsupported provider: {body.provider} (this project serves: {served})"
        )
    roles = _validated_roles(request, body.roles)
    store = AuthSessionStore(database(request))

    if provider.kind == "credentials":
        return await _create_local_user(store, body, roles)
    return await _create_pending_user(store, body, roles)


async def _create_local_user(store: AuthSessionStore, body: AdminUserCreate, roles: list[str]) -> dict:
    """A complete local account: address, secret and roles, usable the moment this returns.

    The login is an email under retired record 0069; current contract: ADR 0237, so this account is the same
    row a later Google or OIDC sign-in for that address will resolve to. A row an operator already pre-created
    for the address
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
    # keyed by the normalized address (retired record 0069; current contract: ADR 0237), so anything this
    # accepts that a sign-in would normalize differently — or reject outright — is a grant nobody can ever
    # claim: `ada@localhost`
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


# ------------------------------------------------------------------
# Linked identities — the explicit operations (ADR 0237)
# ------------------------------------------------------------------


async def identity_account(request: Request, key: str) -> str:
    try:
        return await AuthSessionStore(database(request)).resolve_account_key(key)
    except IdentityLinkRefused as exc:
        raise HTTPException(status_code=404 if isinstance(exc, LinkTargetMissing) else 409, detail=str(exc)) from exc


@admin_router.get("/users/{user_id}/identities", response_model=AccountIdentitiesResponse)
async def list_account_identities(user_id: str, request: Request) -> dict:
    """Every identity that proves an account, and the unspent link grants naming it."""
    _require_launcher(request)
    user_id = await identity_account(request, user_id)
    store = AuthSessionStore(database(request))
    if await store.get_account(user_id) is None:
        raise HTTPException(status_code=404, detail="Unknown user")
    return {"identities": await store.identities_of(user_id), "link_grants": await store.link_grants_of(user_id)}


@admin_router.post("/users/{user_id}/identities", response_model=IdentityResponse, status_code=201)
async def link_account_identity(user_id: str, body: IdentityLink, request: Request) -> dict:
    """Link an identity to an account — the operator's explicit link, by provider and subject.

    No address is compared: an operator who knows the subject (an Entra object id from the tenant's
    directory, say) is the authority here. A subject proving another account is a 409 and is never
    moved; one already proving this account is answered as it is.
    """
    _require_launcher(request)
    user_id = await identity_account(request, user_id)
    try:
        linked = await AuthSessionStore(database(request)).link_identity(
            user_id,
            provider=body.provider,
            subject=body.subject,
            issuer=body.issuer,
            method="admin",
            linked_by=body.linked_by,
        )
    except IdentityLinkRefused as exc:
        status = 404 if isinstance(exc, LinkTargetMissing) else 409
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    logger.info("Identity of %s linked to account '%s' by an operator", body.provider, user_id)
    return linked


@admin_router.post("/users/{user_id}/identities/unlink", status_code=200)
async def unlink_account_identity(user_id: str, body: IdentityRef, request: Request) -> dict:
    """Unlink one identity from an account and end the sessions it opened — the revocation of one
    way in. The account, its history and its other identities stay."""
    _require_launcher(request)
    user_id = await identity_account(request, user_id)
    unlinked = await AuthSessionStore(database(request)).unlink_identity(
        user_id, provider=body.provider, subject=body.subject
    )
    if not unlinked:
        raise HTTPException(status_code=404, detail="That identity does not prove this account")
    logger.info("Identity of %s unlinked from account '%s' by an operator", body.provider, user_id)
    return {"user_id": user_id, "provider": body.provider, "subject": body.subject, "unlinked": True}


@admin_router.post("/users/{user_id}/link-grants", response_model=LinkGrantResponse, status_code=201)
async def grant_account_link(user_id: str, body: LinkGrantCreate, request: Request) -> dict:
    """Let the next verified sign-in through ``provider`` asserting ``address`` link to this account.

    What an operator does instead of linking by address: a person moving to another issuer, or whose
    first sign-in through a second one was refused because the address is already in use here.
    One-time, expiring, and never able to move an identity that is already linked.
    """
    _require_launcher(request)
    user_id = await identity_account(request, user_id)
    try:
        grant = await AuthSessionStore(database(request)).grant_link(
            user_id,
            provider=body.provider,
            address=body.address,
            expires_in=timedelta(hours=body.expires_in_hours),
            created_by=body.created_by,
        )
    except IdentityLinkRefused as exc:
        status = 404 if isinstance(exc, LinkTargetMissing) else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    logger.info("Link grant for %s / %s to account '%s'", body.provider, mask_email(body.address), user_id)
    return grant


@admin_router.post("/users/{user_id}/link-grants/withdraw", status_code=200)
async def withdraw_account_link_grant(user_id: str, body: LinkGrantRef, request: Request) -> dict:
    """Withdraw an unspent link grant naming this account."""
    _require_launcher(request)
    user_id = await identity_account(request, user_id)
    store = AuthSessionStore(database(request))
    normalized = normalize_email(body.address)
    if not any(
        grant["provider"] == body.provider and grant["address"] == normalized
        for grant in await store.link_grants_of(user_id)
    ):
        raise HTTPException(status_code=404, detail="No such link grant for this account")
    await store.withdraw_link_grant(provider=body.provider, address=body.address)
    return {"user_id": user_id, "provider": body.provider, "address": normalized, "withdrawn": True}
