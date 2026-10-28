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
from typing import TYPE_CHECKING

from fastapi import Request
from rb2.core.identity import PlaceAccount, PlaceCreated
from rb2.core.principal import PLACE
from rb2.serve.identity import (
    Absent,
    IdentityOutcome,
    LauncherIdentityProvider,
    LinkRefused,
    Principal,
    Rejected,
    Resolved,
)

from .config import embed_signing_secret
from .credentials import normalize_email
from .embed_tokens import verify_embed_token
from .providers import claim_is_true
from .session_store import PLACE_KIND, AuthSessionStore, account_kind, new_account_id, session_store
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
    return await _project_access(AuthSessionStore(request.app.state.db), principal)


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

    This function is the **sole writer of** ``Principal.roles`` (ADR 0073), and that is what makes
    the field worth trusting for a decision: whatever the caller's identity provider said, the roles
    on the resolved principal are the ones this project's administrator recorded and nothing else.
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
        # A credential naming a place's account (ADR 0197): a launcher assertion mapped onto it, an
        # embed token minted with its id. A place is resolved only through its own linked identity;
        # over HTTP nobody is a place, and a person's credential cannot become one.
        return Rejected("That account is a shared place, which nobody signs in as", status_code=403)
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
            if getattr(request.app.state, "auth_requires_hook", False):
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
        session = await session_store(request.app).get_session(session_id)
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


#: A provider name for a place's identity ends with this (``slack-place``): the one spelling rule that
#: keeps a person's link and a place's provisioning from ever writing the same identity row.
PLACE_PROVIDER_SUFFIX = "-" + PLACE


class LinkedIdentityDirectory:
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
    holds (ADR 0069's trust statement about an issuer's verified address, applied to a link). A
    refusal is :class:`~rb2.serve.identity.LinkRefused` with a reason the surface shows the person.

    Places (ADR 0197) are kept here too — :class:`~rb2.core.identity.PlaceAccounts`: an account row
    with ``kind: "place"``, no address and no credential, linked to the place's own identity
    (``<channel>-place``, ``<workspace>:<place>``). It is resolved by the same read, so its roles and
    disabled bit are the administrator's like anyone's, and every person path — a sign-in, a link, an
    HTTP credential naming its id — refuses it. ``create_place_if_absent`` is the create-only half an
    automatic place policy uses (:class:`~rb2.core.identity.PlaceCreation`, ADR 0207): it never
    re-enables, re-roles or renames an account that is already there.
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
        if (kind == PLACE_KIND) != provider.endswith(PLACE_PROVIDER_SUFFIX):
            # A place is reached only under a place provider, and a person never is (ADR 0197): a
            # mismatched row means a link written by something other than this module — nobody.
            return None
        email = row.get("email") if kind != PLACE_KIND else None
        principal = Principal(
            user_id=user_id,
            # The account's stored tenant, decided once at creation (ADR 0045) — the same fallback
            # SessionCookieProvider applies to a row from before the column existed. A place's is the
            # trusted tenant it was provisioned into, never derived from whoever spoke there.
            tenant_key=str(row.get("tenant_key") or user_id),
            email=email,
            # From the address row, not a copy on the account: one place decides whether an address
            # is proven (the same read `list_users` makes).
            email_verified=AuthSessionStore._address_verified_in(view, email) if email else False,
            groups=[],
            kind=kind,
        )
        return principal, (list(row.get("roles", [])), bool(row.get("disabled")))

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
        if account_kind(row) == PLACE_KIND or provider.endswith(PLACE_PROVIDER_SUFFIX):
            # A person's link never lands on a place, and a place's identity is provisioned, never
            # linked by somebody's consent (ADR 0197).
            raise LinkRefused("A shared place's account cannot be linked to a person's sign-in.")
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
            AuthSessionStore._link_identity_in(txn, provider, subject, user_id)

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

    # --- places (ADR 0197) -----------------------------------------------------------------------

    async def provision_place(
        self, *, provider: str, subject: str, tenant_key: str, name: str | None, roles: Sequence[str]
    ) -> PlaceAccount:
        return await self._db.awrite(
            lambda txn: self._provision_place_in(txn, provider, subject, tenant_key, name, list(roles)),
            AUTH.module_id,
        )

    async def update_place(
        self,
        *,
        provider: str,
        subject: str,
        roles: Sequence[str] | None = None,
        disabled: bool | None = None,
        name: str | None = None,
    ) -> PlaceAccount | None:
        wanted = list(roles) if roles is not None else None
        return await self._db.awrite(
            lambda txn: self._update_place_in(txn, provider, subject, wanted, disabled, name), AUTH.module_id
        )

    async def place(self, provider: str, subject: str) -> PlaceAccount | None:
        return await self._db.aread(lambda view: self._place_in(view, provider, subject))

    async def create_place_if_absent(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        name: str | None,
        roles: Sequence[str],
        creation_key: str,
    ) -> PlaceCreated:
        wanted = list(roles)
        return await self._db.awrite(
            lambda txn: self._create_place_if_absent_in(txn, provider, subject, tenant_key, name, wanted, creation_key),
            AUTH.module_id,
        )

    @staticmethod
    def _create_place_if_absent_in(  # noqa: PLR0913 — one place, field by field
        txn: WriteView,
        provider: str,
        subject: str,
        tenant_key: str,
        name: str | None,
        roles: list[str],
        creation_key: str,
    ) -> PlaceCreated:
        """Check and create in one transaction (ADR 0207). An account already linked to the identity
        is answered exactly as it is stored — never re-enabled, never re-roled — and counts as this
        creation's only when it carries the same ``creation_key`` (a retry after the caller's next
        write failed)."""
        if not provider.endswith(PLACE_PROVIDER_SUFFIX) or not subject or not tenant_key or not creation_key:
            raise LinkRefused("A place is created under a place provider, with a subject, a tenant and a creation key.")
        linked = AuthSessionStore._resolve_identity_in(txn, provider, subject)
        if linked is not None:
            row = txn.get(USERS, (linked,))
            if row is None or account_kind(row) != PLACE_KIND:
                raise LinkRefused("That place's identity already proves somebody's account.")
            if str(row.get("tenant_key")) != tenant_key:
                raise LinkRefused("That place is bound to a different organisation and cannot be moved.")
            account = LinkedIdentityDirectory._place_in(txn, provider, subject)
            assert account is not None
            return PlaceCreated(account=account, created=row.get("creation_key") == creation_key)
        now = now_utc()
        user_id = new_account_id()
        txn.put(
            USERS,
            (user_id,),
            {
                "kind": PLACE_KIND,
                "email": None,
                "name": name,
                "picture": None,
                "hd": None,
                "provider": provider,
                "tenant_key": tenant_key,
                "created_at": now,
                "updated_at": now,
                "roles": sorted(set(roles)),
                "disabled": False,
                "creation_key": creation_key,
            },
        )
        AuthSessionStore._link_identity_in(txn, provider, subject, user_id)
        account = LinkedIdentityDirectory._place_in(txn, provider, subject)
        assert account is not None
        return PlaceCreated(account=account, created=True)

    @staticmethod
    def _place_in(view: ReadView, provider: str, subject: str) -> PlaceAccount | None:
        user_id = AuthSessionStore._resolve_identity_in(view, provider, subject)
        row = view.get(USERS, (user_id,)) if user_id is not None else None
        if user_id is None or row is None or account_kind(row) != PLACE_KIND:
            return None
        return PlaceAccount(
            user_id=user_id,
            tenant_key=str(row["tenant_key"]),
            provider=provider,
            subject=subject,
            name=row.get("name"),
            roles=tuple(row.get("roles", [])),
            disabled=bool(row.get("disabled")),
        )

    @staticmethod
    def _provision_place_in(
        txn: WriteView, provider: str, subject: str, tenant_key: str, name: str | None, roles: list[str]
    ) -> PlaceAccount:
        """Create the place's account and identity, or re-enable the one there — one transaction, so
        two administrators enabling one place at once make one account."""
        if not provider.endswith(PLACE_PROVIDER_SUFFIX) or not subject or not tenant_key:
            raise LinkRefused("A place is provisioned under a place provider, with a subject and a tenant.")
        linked = AuthSessionStore._resolve_identity_in(txn, provider, subject)
        now = now_utc()
        if linked is not None:
            row = txn.get(USERS, (linked,))
            if row is None or account_kind(row) != PLACE_KIND:
                raise LinkRefused("That place's identity already proves somebody's account.")
            if str(row.get("tenant_key")) != tenant_key:
                # Never moved: its conversations, memory and grants are the old tenant's.
                raise LinkRefused("That place is bound to a different organisation and cannot be moved.")
            row.update(roles=sorted(set(roles)), disabled=False, updated_at=now)
            if name:
                row["name"] = name
            txn.put(USERS, (linked,), row)
            user_id = linked
        else:
            user_id = new_account_id()
            row = {
                "kind": PLACE_KIND,
                "email": None,
                "name": name,
                "picture": None,
                "hd": None,
                "provider": provider,
                "tenant_key": tenant_key,
                "created_at": now,
                "updated_at": now,
                "roles": sorted(set(roles)),
                "disabled": False,
            }
            txn.put(USERS, (user_id,), row)
            AuthSessionStore._link_identity_in(txn, provider, subject, user_id)
        return LinkedIdentityDirectory._place_in(txn, provider, subject)  # type: ignore[return-value]

    @staticmethod
    def _update_place_in(
        txn: WriteView,
        provider: str,
        subject: str,
        roles: list[str] | None,
        disabled: bool | None,
        name: str | None,
    ) -> PlaceAccount | None:
        place = LinkedIdentityDirectory._place_in(txn, provider, subject)
        if place is None:
            return None
        row = txn.get(USERS, (place.user_id,))
        assert row is not None
        if roles is not None:
            row["roles"] = sorted(set(roles))
        if disabled is not None:
            row["disabled"] = disabled
        if name:
            row["name"] = name
        row["updated_at"] = now_utc()
        txn.put(USERS, (place.user_id,), row)
        return LinkedIdentityDirectory._place_in(txn, provider, subject)
