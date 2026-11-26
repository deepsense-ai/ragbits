"""What this package contributes to :mod:`rb2.serve.identity`: three ways to recognize a caller,
and the request-free half of the seam for a channel that has no request from the person (ADR 0186).

An embedded widget presents ``Authorization: Bearer <embed-token>``; a browser signed in through a
launcher that owns sign-in arrives with the launcher's signed ``x-ragbits-user-token`` (ADR 0144); a
browser signed in here presents the ``session_id`` cookie. Bearer is checked first — the widget case
needs no login round trip of its own, and a page that sends both means the host minted a token for a
specific user, which is more specific than whatever session the browser happens to be carrying. A Slack message presents
neither: the channel hands the runtime the transport's ``(provider, subject)`` and
:class:`LinkedIdentityDirectory` answers from ``auth/identities`` — the same table a sign-in links
through — with the same three outcomes.

This replaced a hand-written ``get_principal`` that walked the same two mechanisms and then fell
back to the dev principal. The walk is core's now; what is left here is the two mechanisms, each
answering only for itself. The rule that survived the move intact — and the reason
:class:`~rb2.serve.identity.Rejected` exists — is that a credential which is *presented and invalid*
never falls through to the next mechanism.

**Recognizing a caller and admitting them are separate questions**, and only the first differs
between the two mechanisms. Whether this project still admits the person is ``auth/users``' answer
and it is the same either way, so both providers end in :func:`_with_project_access` rather than
each carrying its own copy of the rule — which is how the bearer path came to be missing it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING

from fastapi import Request
from rb2.ext import Principal
from rb2.ext.http import LauncherIdentityProvider, database
from rb2.ext.identity import (
    ORIGIN_AUTOMATIC,
    ORIGIN_MANUAL,
    ORIGIN_UNKNOWN,
    Absent,
    AccountRecord,
    IdentityOutcome,
    LinkRefused,
    LocationCreated,
    Rejected,
    Resolved,
    ServiceAccount,
)

from .config import embed_signing_secret
from .credentials import normalize_email
from .embed_tokens import verify_embed_token
from .providers import claim_is_true
from .service_account_keys import ServiceAccountKeyStore
from .session_store import (
    LOCATION_PROVIDER_SUFFIX,
    SERVICE_ACCOUNT_KIND,
    SERVICE_ACCOUNT_PROVIDER,
    AuthSessionStore,
    account_kind,
    account_origin,
    effective_roles,
    new_account_id,
    session_store,
)
from .state import auth_state
from .tables import AUTH, IDENTITIES, USERS, now_utc

if TYPE_CHECKING:
    from rb2.db import Database, ReadView, WriteView

logger = logging.getLogger(__name__)

_BEARER_PREFIX = "bearer "

#: Where the launcher's proxy names the signed-in person's application session (ADR 0144), and the
#: scope it signs that assertion for — distinct from every launcher administration credential.
LAUNCHER_USER_HEADER = "x-ragbits-user-token"
LAUNCHER_USER_SCOPE = "application-user"


async def _with_project_access(request: Request, principal: Principal) -> IdentityOutcome:
    """The request-shaped entry to :func:`_project_access` — the only thing it takes off the request
    is the app's database. Both HTTP providers end here; the request-free path ends in the body."""
    return await _project_access(AuthSessionStore(database(request)), principal)


async def _project_access(
    store: AuthSessionStore, principal: Principal, *, access: tuple[list[str], bool] | None = None
) -> IdentityOutcome:
    """Apply this project's own record of the user — the operator-managed half of who they are.

    ``access`` is the ``(roles, disabled)`` pair when the caller already holds the user's row (the
    request-free resolver reads it in the same snapshot as the link); otherwise it is read here.

    Shared by both providers on purpose, and by the request-free resolver (ADR 0186). Authenticating
    a caller and deciding whether this project still admits them are separate questions, and the
    second one has the same answer however the first was answered: an operator who disables someone
    means it for every credential they hold — a Slack message included. Each provider having its own
    copy of that rule is how the rule ends up on only one of them.

    ``disabled`` refuses outright, so a revocation lands on the next request rather than whenever
    the caller's session or token happens to expire.

    This function writes ``Principal.roles`` from this project's own directory (ADR 0073), and that
    is what makes the field worth trusting for a decision: whatever the caller's identity provider
    said, the roles on the resolved principal are the ones this project's administrator recorded and
    nothing else. Core's :func:`~rb2.core.scopes.apply_account_authority` has the last word after
    it, for an account the console has recorded (ADR 0222).
    Roles keep merging into ``groups`` as well, unchanged — that is where an agent has always read
    them, and the copy runs in the safe direction, since it cannot put an IdP's group name into
    ``roles``.
    """
    if access is not None:
        roles, disabled = access
        kind = principal.kind
    else:
        roles, disabled, kind = await store.get_account_access(principal.user_id)
    if kind != principal.kind:
        # A credential naming a service account (ADR 0220): a launcher assertion mapped onto it, an
        # embed token minted with its id. A service account is resolved through a location's identity, or
        # over HTTP by one of its own keys (ADR 0266), which says so; a person's credential cannot become one.
        return Rejected("That account is a service account, which nobody signs in as", status_code=403)
    if disabled:
        # A real, valid credential belonging to someone an administrator switched off. 403 rather
        # than 401: the credential is fine, the person is not, and a client that retries the login
        # flow will only arrive back here.
        return Rejected("User access is disabled", status_code=403)
    if not roles:
        # `roles` is still assigned — sole-writer has to mean *overwrites*, or a principal that
        # arrived carrying roles (a provider bug, a third-party identity provider filling in a field
        # that is not its to fill) keeps them for the whole request, precisely in the case the
        # directory says the user is entitled to none.
        #
        # `groups`, though, is handed back exactly as it arrived. Folding it through
        # `sorted(set(...))` here too would be tidier and is wrong: an unroled user's group order is
        # the identity provider's, this function has no business normalising it, and the whole
        # premise of adding `roles` is that nothing observable about `groups` changes.
        return Resolved(replace(principal, roles=[]))
    return Resolved(replace(principal, roles=roles, groups=sorted(set(principal.groups + roles))))


class EmbedTokenProvider:
    """The embedded-widget handoff: a short-lived HMAC token the host's own backend minted.

    No session row and no login round trip of its own, which is what lets the widget work on a
    third-party page that cannot run the OAuth2 redirect flow (see :mod:`rb2.auth.embed_tokens`).

    It is not, however, the whole authorization answer. The token says the host authenticated this
    user at mint time and nothing about now, so this provider still reads the project's own
    ``auth/users`` record on every request. Skipping that — as it originally did — left an
    operator's revocation with no effect on an embedded widget until the host stopped minting,
    which is a delay, not a revocation. It costs one indexed point read.
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        header = request.headers.get("authorization")
        if not header or not header.lower().startswith(_BEARER_PREFIX):
            return Absent()
        secret = embed_signing_secret()
        principal = verify_embed_token(header[len(_BEARER_PREFIX) :].strip(), secret) if secret else None
        if principal is None:
            # Also covers "this server has no embed secret configured": someone presented a bearer
            # token, and we cannot say it is good, so it is not.
            return Rejected("Invalid or expired embed token")
        return await _with_project_access(request, principal)


class SessionCookieProvider:
    """The signed-in browser: a ``session_id`` cookie, issued by whichever provider signed them in.

    Reads ``auth/sessions`` directly rather than routing through ``auth_config.backend(...)``. The
    session row is not Google's — the OAuth2 callback and the local password login write the same
    row (see :func:`rb2.auth.backends.new_session`) and only differ in how they decided to write
    it, which is over by the time a cookie comes back. Going through the OAuth2 backend meant a
    server with password sign-in but no Google client had ``auth_config is None`` and rejected every
    valid session it had just issued: signed in, then 401 on the next request.
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        session_id = request.cookies.get("session_id")
        if not session_id:
            return Absent()
        return await _session_principal(request, session_id)


class LauncherSessionProvider:
    """The browser signed in through a launcher that owns sign-in (ADR 0144).

    The launcher keeps the browser's cookie to itself and hands this instance a short-lived Ed25519
    assertion instead, naming the application session the login hook wrote here
    (:mod:`rb2.auth.launcher_login`). Verified for this instance and the ``application-user``
    scope before a byte of it is read; the session it names is then read like a cookie's. Without
    this, the session every shared sign-in creates was unreachable: signed in at the launcher, then
    401 from the application on the next request.

    A presented assertion is verified against the launcher's public key. An invalid credential
    is rejected rather than falling through to another identity.
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        outcome = await LauncherIdentityProvider().resolve(request)
        if not isinstance(outcome, Resolved):
            return outcome
        assertion = outcome.principal
        if assertion.application_session_id:
            outcome = await _session_principal(request, assertion.application_session_id)
            if not isinstance(outcome, Resolved):
                return outcome
            principal = outcome.principal
            if principal.user_id != assertion.user_id:
                return Rejected("Launcher application account mismatch")
        else:
            state = auth_state(request)
            if state is not None and state.requires_hook:
                return Rejected("This application requires its launcher login hook")
            outcome = await _with_project_access(request, assertion)
            if not isinstance(outcome, Resolved):
                return outcome
            principal = outcome.principal
        return Resolved(
            replace(
                principal,
                console_permissions=assertion.console_permissions,
                console_denies=assertion.console_denies,
                console_role=assertion.console_role,
                application_session_id=assertion.application_session_id,
            )
        )


async def _session_principal(request: Request, session_id: str) -> IdentityOutcome:
    """The person an ``auth/sessions`` row names, however the request came to name it.

    Reads the row directly rather than routing through ``auth_config.backend(...)``: the OAuth2
    callback, the password login and the launcher's login hook all write the same row and differ
    only in how they decided to write it.
    """
    try:
        session = await session_store(request).get_session(session_id)
    except Exception:
        # Reported as unavailable rather than as a bad session, which is what the OAuth2
        # backend's `validate_session` used to fold this into. A storage blip is not a reason
        # to tell every signed-in browser its cookie is invalid — that reads as a mass sign-out
        # and sends everyone back through a login that will fail the same way.
        logger.exception("Session lookup failed")
        return Rejected("Session storage is unavailable", status_code=503)
    if session is None:
        return Rejected("Invalid or expired session")
    user = session.user
    return await _with_project_access(
        request,
        Principal(
            user_id=user.user_id,
            # Decided once, at authentication time (see OAuth2Provider.tenant_key_for) — never
            # re-derived here from a claim that may since have changed.
            tenant_key=str(user.metadata.get("tenant_key") or user.user_id),
            email=user.email,
            email_verified=claim_is_true(user.metadata.get("verified_email")),
            groups=list(user.groups),
        ),
    )


def _stamp(value: object) -> str | None:
    """A stored timestamp on the wire, whichever shape the row keeps it in."""
    return value.isoformat() if isinstance(value, datetime) else str(value) if value else None


def _name_subject(tenant_key: str, name: str) -> str:
    """The identity subject of a service account's name, length-prefixed so no tenant reads into another."""
    return f"{len(tenant_key)}:{tenant_key}:{name}"


class LinkedIdentityDirectory(ServiceAccountKeyStore):
    """The request-free half of the identity seam (ADR 0186), over this project's own tables.

    A channel that holds no request from the person — a Slack message names the workspace and user
    that sent it, and nothing else — asks the runtime who ``(provider, subject)`` is. The answer comes
    from ``auth/identities``, the table a sign-in links through, so a subject someone linked
    deliberately and one linked at first verified sight are the same thing to this read; and it ends
    in :func:`_project_access`, so the disabled bit and the roles hold on this path exactly as they do
    for a cookie or an embed token. The principal carries no identity-provider ``groups``: there is
    no ID token in hand, only the project's own record.

    ``link`` records a subject for an account the caller has already authenticated by other means —
    a signed-in browser finishing a connection's consent round trip. The rule is this project's:
    a live, same-tenant account, and an address the provider calls verified that the account already
    holds (retired record 0069; current contract: ADR 0237's trust statement about an issuer's verified
    address, applied to a link). A refusal is :class:`~rb2.serve.identity.LinkRefused` with a reason the
    surface shows the person.

    Service accounts (ADR 0220) are kept here too — :class:`~rb2.core.identity.ServiceAccounts`: an
    account row with ``kind: "service_account"``, no address and no credential, its unique name held as
    a ``service-account`` / ``<tenant>:<name>`` identity, and each location assigned to it an identity of
    its own (``<channel>-location``, ``<workspace>:<location>``). A location is resolved by the same read,
    so the account's roles and disabled bit are the administrator's like anyone's, and every person
    path — a sign-in, a link, an HTTP credential naming its id — refuses it. The one HTTP credential a
    service account has is a key an operator minted for it (:class:`~rb2.core.identity.ServiceAccountKeys`,
    ADR 0266), inherited from :class:`~rb2.auth.service_account_keys.ServiceAccountKeyStore`.
    ``create_location_if_absent`` is the create-only half an automatic location policy uses
    (:class:`~rb2.core.identity.LocationCreation`, ADR 0207): it never moves an assigned location or
    changes the account it is on.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    # --- who a subject is ----------------------------------------------------------------------

    async def principal_for(self, provider: str, subject: str) -> IdentityOutcome:
        # One snapshot per message: the link, the account row and its access are read together, and
        # the access rule is still the one function every provider ends in (ADR 0073).
        found = await self._db.aread(lambda view: self._principal_in(view, provider, subject))
        if found is None:
            return Absent()
        principal, access = found
        return await _project_access(AuthSessionStore(self._db), principal, access=access)

    @staticmethod
    def _principal_in(view: ReadView, provider: str, subject: str) -> tuple[Principal, tuple[list[str], bool]] | None:
        user_id = AuthSessionStore._resolve_identity_in(view, provider, subject)
        if user_id is None:
            return None
        row = view.get(USERS, (user_id,))
        if row is None or row.get("pending"):
            # A pending row is an operator's grant nobody has claimed yet; nothing can be linked to
            # it, so a link pointing there is stale, and "nobody" is the honest answer.
            return None
        kind = account_kind(row)
        if (kind == SERVICE_ACCOUNT_KIND) != provider.endswith(LOCATION_PROVIDER_SUFFIX):
            # A location is reached only under a location provider, and a person never is (ADR 0197): a
            # mismatched row means a link written by something other than this module — nobody.
            return None
        email = row.get("email") if kind != SERVICE_ACCOUNT_KIND else None
        principal = Principal(
            user_id=user_id,
            # The account's stored tenant, decided once at creation (ADR 0045) — the same fallback
            # SessionCookieProvider applies to a row from before the column existed. A location's is the
            # trusted tenant it was provisioned into, never derived from whoever spoke there.
            tenant_key=str(row.get("tenant_key") or user_id),
            email=email,
            # From the address row, not a copy on the account: one place decides whether an address
            # is proven (the same read `list_users` makes).
            email_verified=AuthSessionStore._address_verified_in(view, email) if email else False,
            groups=[],
            kind=kind,
        )
        # The assigned roles plus any live group-derived ones, as every other admitting read (ADR 0237).
        return principal, (effective_roles(row), bool(row.get("disabled")))

    # --- recording and forgetting a subject ------------------------------------------------------

    async def link(
        self,
        *,
        user_id: str,
        tenant_key: str,
        provider: str,
        subject: str,
        email: str | None,
        email_verified: bool,
    ) -> None:
        await self._db.awrite(
            lambda txn: self._link_in(
                txn,
                user_id=user_id,
                tenant_key=tenant_key,
                provider=provider,
                subject=subject,
                email=email,
                email_verified=email_verified,
            ),
            AUTH.module_id,
        )

    @staticmethod
    def _link_in(
        txn: WriteView,
        *,
        user_id: str,
        tenant_key: str,
        provider: str,
        subject: str,
        email: str | None,
        email_verified: bool,
    ) -> None:
        """Check and write in one transaction, so the subject cannot be claimed between them."""
        issuer = provider.capitalize()
        row = txn.get(USERS, (user_id,))
        if row is None or row.get("pending"):
            raise LinkRefused("Sign in to this project first, then connect your account.")
        if (
            account_kind(row) == SERVICE_ACCOUNT_KIND
            or provider.endswith(LOCATION_PROVIDER_SUFFIX)
            or provider == SERVICE_ACCOUNT_PROVIDER
        ):
            # A person's link never lands on a service account, and a location's identity is assigned,
            # never linked by somebody's consent (ADR 0220).
            raise LinkRefused("A service account cannot be linked to a person's sign-in.")
        if row.get("disabled"):
            raise LinkRefused("Your access to this project has been deactivated — contact your IT team.")
        if str(row.get("tenant_key") or user_id) != tenant_key:
            raise LinkRefused("That account belongs to a different organisation than the one you are signed in to.")
        # The address rule: the provider must call it verified, and it must already be one of this
        # account's own, current addresses. Whether it is held by *someone else* is not said — "not
        # one of yours" is the whole answer, and it does not confirm the address exists here.
        normalized = normalize_email(email) if email else ""
        if not normalized or not email_verified:
            raise LinkRefused(
                f"{issuer} did not vouch for a verified e-mail address, so that account cannot be matched to yours."
            )
        holder = AuthSessionStore._account_for_address_in(txn, normalized)
        if holder != user_id or not AuthSessionStore._address_verified_in(txn, normalized):
            raise LinkRefused(
                f"The e-mail on that {issuer} account ({normalized}) is not one of the addresses on your account "
                "here. Use the account with the same e-mail, or ask an administrator to add the address."
            )
        linked = AuthSessionStore._resolve_identity_in(txn, provider, subject)
        if linked is not None and linked != user_id:
            raise LinkRefused(f"That {issuer} account is already linked to a different user of this project.")
        if linked is None:
            AuthSessionStore._link_identity_in(txn, provider, subject, user_id, email=normalized, method="link")

    async def unlink(self, *, user_id: str, provider: str) -> int:
        return await self._db.awrite(lambda txn: self._unlink_in(txn, user_id, provider), AUTH.module_id)

    @staticmethod
    def _unlink_in(txn: WriteView, user_id: str, provider: str) -> int:
        # A prefix scan over one provider's subjects — bounded by the users who linked that provider —
        # rather than a second index whose only reader would be this occasional call.
        doomed = [key for key, row in txn.prefix(IDENTITIES, provider) if row.get("user_id") == user_id]
        for key in doomed:
            txn.delete(IDENTITIES, key)
        return len(doomed)

    # --- service accounts (ADR 0220) --------------------------------------------------------------

    async def provision_location(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: Sequence[str],
        origin_source: str | None = None,
    ) -> ServiceAccount:
        wanted = list(roles)
        return await self._db.awrite(
            lambda txn: self._provision_location_in(
                txn, provider, subject, tenant_key, service_account, wanted, origin_source
            ),
            AUTH.module_id,
        )

    async def update_service_account(
        self,
        *,
        tenant_key: str,
        name: str,
        roles: Sequence[str] | None = None,
        disabled: bool | None = None,
    ) -> ServiceAccount | None:
        wanted = list(roles) if roles is not None else None
        return await self._db.awrite(
            lambda txn: self._update_service_account_in(txn, tenant_key, name, wanted, disabled), AUTH.module_id
        )

    async def location(self, provider: str, subject: str) -> ServiceAccount | None:
        return await self._db.aread(lambda view: self._location_in(view, provider, subject))

    async def accounts(self, tenant_key: str) -> list[AccountRecord]:
        """Core's :class:`~rb2.core.identity.AccountInventory`: every account of a tenant, marked
        with the stored ``kind``. A pending grant carries no tenant yet, and is listed in each."""

        def read(view: ReadView) -> list[AccountRecord]:
            records = []
            for (user_id,), row in view.prefix(USERS):
                tenant = row.get("tenant_key") or (None if row.get("pending") else user_id)
                if tenant not in (None, tenant_key):
                    continue
                kind = account_kind(row)
                email = row.get("email") if kind != SERVICE_ACCOUNT_KIND else None
                records.append(
                    AccountRecord(
                        user_id=user_id,
                        tenant_key=tenant_key,
                        kind=kind,
                        name=row.get("name"),
                        email=email,
                        email_verified=AuthSessionStore._address_verified_in(view, email) if email else False,
                        origin=account_origin(row),
                        origin_source=row.get("origin_source"),
                        disabled=bool(row.get("disabled")),
                        pending=bool(row.get("pending")),
                        roles=tuple(row.get("roles", [])),
                        created_at=_stamp(row.get("created_at")),
                    )
                )
            return records

        return await self._db.aread(read)

    async def service_accounts(self, tenant_key: str) -> list[ServiceAccount]:
        def read(view: ReadView) -> list[ServiceAccount]:
            found = (
                self._service_account_in(view, row["user_id"])
                for (_, subject), row in view.prefix(IDENTITIES, SERVICE_ACCOUNT_PROVIDER)
                if subject.startswith(_name_subject(tenant_key, ""))
            )
            return sorted((account for account in found if account is not None), key=lambda account: account.name)

        return await self._db.aread(read)

    async def create_location_if_absent(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: Sequence[str],
        creation_key: str,
        origin_source: str | None = None,
    ) -> LocationCreated:
        wanted = list(roles)
        return await self._db.awrite(
            lambda txn: self._create_location_if_absent_in(
                txn, provider, subject, tenant_key, service_account, wanted, creation_key, origin_source
            ),
            AUTH.module_id,
        )

    @staticmethod
    def _create_location_if_absent_in(  # noqa: PLR0913 — one assignment, field by field
        txn: WriteView,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: list[str],
        creation_key: str,
        origin_source: str | None = None,
    ) -> LocationCreated:
        """Check and assign in one transaction (ADR 0207). A location already assigned is answered
        exactly as it is, and counts as this creation's only when its identity row carries the same
        ``creation_key`` (a retry after the caller's next write failed)."""
        if not provider.endswith(LOCATION_PROVIDER_SUFFIX) or not subject or not tenant_key or not creation_key:
            raise LinkRefused("A location is assigned under a location provider, with a subject, a tenant and a key.")
        current = LinkedIdentityDirectory._assigned_in(txn, provider, subject, tenant_key)
        if current is not None:
            row = txn.get(IDENTITIES, (provider, subject))
            return LocationCreated(account=current, created=(row or {}).get("creation_key") == creation_key)
        account, account_created = LinkedIdentityDirectory._ensure_service_account_in(
            txn, tenant_key, service_account, roles, ORIGIN_AUTOMATIC, origin_source
        )
        txn.put(
            IDENTITIES,
            (provider, subject),
            {"user_id": account.user_id, "linked_at": now_utc(), "creation_key": creation_key, "email": None},
        )
        return LocationCreated(account=account, created=True, account_created=account_created)

    @staticmethod
    def _service_account_in(view: ReadView, user_id: str | None) -> ServiceAccount | None:
        row = view.get(USERS, (user_id,)) if user_id is not None else None
        if user_id is None or row is None or account_kind(row) != SERVICE_ACCOUNT_KIND:
            return None
        return ServiceAccount(
            user_id=user_id,
            tenant_key=str(row["tenant_key"]),
            name=str(row.get("name") or ""),
            roles=tuple(row.get("roles", [])),
            disabled=bool(row.get("disabled")),
            origin=account_origin(row) or ORIGIN_UNKNOWN,
            origin_source=row.get("origin_source"),
            created_at=_stamp(row.get("created_at")),
        )

    @staticmethod
    def _named_in(view: ReadView, tenant_key: str, name: str) -> ServiceAccount | None:
        user_id = AuthSessionStore._resolve_identity_in(view, SERVICE_ACCOUNT_PROVIDER, _name_subject(tenant_key, name))
        return LinkedIdentityDirectory._service_account_in(view, user_id)

    @staticmethod
    def _location_in(view: ReadView, provider: str, subject: str) -> ServiceAccount | None:
        user_id = AuthSessionStore._resolve_identity_in(view, provider, subject)
        return LinkedIdentityDirectory._service_account_in(view, user_id)

    @staticmethod
    def _assigned_in(view: ReadView, provider: str, subject: str, tenant_key: str) -> ServiceAccount | None:
        """The account a location is assigned to, or ``None`` — refusing an identity that proves a
        person, or an assignment in another tenant."""
        linked = AuthSessionStore._resolve_identity_in(view, provider, subject)
        if linked is None:
            return None
        account = LinkedIdentityDirectory._service_account_in(view, linked)
        if account is None:
            raise LinkRefused("That location's identity already proves somebody's account.")
        if account.tenant_key != tenant_key:
            # Never moved: its conversations, memory and grants are the old tenant's.
            raise LinkRefused("That location is bound to a different organisation and cannot be moved.")
        return account

    @staticmethod
    def _ensure_service_account_in(  # noqa: PLR0913 — one account, field by field
        txn: WriteView, tenant_key: str, name: str, roles: list[str], origin: str, origin_source: str | None
    ) -> tuple[ServiceAccount, bool]:
        """The tenant's account of that name as it is, or a new one with ``roles`` — one transaction,
        so two administrators naming a new account at once make one. Answers whether it was made
        here. ``origin`` is recorded with a new account only: reusing one never rewrites how it came
        to exist (ADR 0223)."""
        if not name or not tenant_key:
            raise LinkRefused("A service account has a name and a tenant.")
        existing = LinkedIdentityDirectory._named_in(txn, tenant_key, name)
        if existing is not None:
            return existing, False
        now = now_utc()
        user_id = new_account_id()
        txn.put(
            USERS,
            (user_id,),
            {
                "kind": SERVICE_ACCOUNT_KIND,
                "email": None,
                "name": name,
                "picture": None,
                "hd": None,
                "provider": SERVICE_ACCOUNT_PROVIDER,
                "origin": origin,
                "origin_source": origin_source,
                "tenant_key": tenant_key,
                "created_at": now,
                "updated_at": now,
                "roles": sorted(set(roles)),
                "disabled": False,
            },
        )
        AuthSessionStore._link_identity_in(txn, SERVICE_ACCOUNT_PROVIDER, _name_subject(tenant_key, name), user_id)
        account = LinkedIdentityDirectory._service_account_in(txn, user_id)
        assert account is not None
        return account, True

    @staticmethod
    def _provision_location_in(  # noqa: PLR0913 — one assignment, field by field
        txn: WriteView,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: list[str],
        origin_source: str | None = None,
    ) -> ServiceAccount:
        """Assign the location, moving it if it is assigned elsewhere — one transaction with the
        account's creation."""
        if not provider.endswith(LOCATION_PROVIDER_SUFFIX) or not subject or not tenant_key:
            raise LinkRefused("A location is assigned under a location provider, with a subject and a tenant.")
        LinkedIdentityDirectory._assigned_in(txn, provider, subject, tenant_key)
        account, _ = LinkedIdentityDirectory._ensure_service_account_in(
            txn, tenant_key, service_account, roles, ORIGIN_MANUAL, origin_source
        )
        AuthSessionStore._link_identity_in(txn, provider, subject, account.user_id)
        return account

    @staticmethod
    def _update_service_account_in(
        txn: WriteView, tenant_key: str, name: str, roles: list[str] | None, disabled: bool | None
    ) -> ServiceAccount | None:
        account = LinkedIdentityDirectory._named_in(txn, tenant_key, name)
        if account is None:
            return None
        row = txn.get(USERS, (account.user_id,))
        assert row is not None
        if roles is not None:
            row["roles"] = sorted(set(roles))
        if disabled is not None:
            row["disabled"] = disabled
        row["updated_at"] = now_utc()
        txn.put(USERS, (account.user_id,), row)
        return LinkedIdentityDirectory._service_account_in(txn, account.user_id)
