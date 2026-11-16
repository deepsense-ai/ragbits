"""ragbits-db-backed ``SessionStore`` behind every sign-in provider.

Rewritten from the sync-psycopg version: same public async surface, but the rows now live in the
embedded redb file under the ``auth`` module namespace (see ``tables.py`` for every table and key
shape). SQL's implicit machinery becomes explicit here: the upsert's ``ON CONFLICT`` is a
get-before-put inside the write transaction, the by-email lookup is two point reads down the
``addresses`` index rather than a scan (ADR 0071), consume-once state deletion is get+check+delete
in ONE write transaction, and the TTL sweep walks the ``sessions_by_expiry`` index instead of a
``WHERE expires_at <= now()`` delete.

The caller hands in the process-wide :class:`rb2.db.Database`; there is no connection lifecycle
to own. Write bodies are factored as ``_x_in(txn, ...)`` helpers so they compose inside a single
``awrite`` transaction without ever nesting one.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from fastapi import Request
from rb2.db import Database, ReadView, WriteView, pack_key
from rb2.ext.http import database
from rb2.ext.identity import ACCOUNT_ORIGINS, ORIGIN_UNKNOWN

from .bearers import forget_accounts_in, sweep_expired_in
from .credentials import PASSWORD_PROVIDER, Credential, mask_email, normalize_email
from .state import auth_state
from .tables import (
    ADDRESSES,
    AUTH,
    CREDENTIALS,
    IDENTITIES,
    LINK_GRANTS,
    OAUTH_STATES,
    SESSIONS,
    SESSIONS_BY_EXPIRY,
    USERS,
    now_utc,
    to_ms,
)
from .types import DirectoryUser, Session, SessionStore, User

_STATE_TTL_MINUTES = 10


class ConsumedState(NamedTuple):
    """What a one-time OAuth2 state was holding, and whether it was still valid.

    A named tuple rather than a bare one because it kept growing members: the fields are readable
    at the call sites that only care about one of them, and adding one is a field rather than a
    fourth anonymous position nobody can name.
    """

    valid: bool
    return_to: str | None
    #: The PKCE verifier minted with this state, or ``None`` for a flow that used no PKCE.
    code_verifier: str | None
    #: The nonce minted with this state, which the ID token has to carry back (ADR 0072). ``None``
    #: only for a row written before this field existed — a live flow always has one.
    nonce: str | None = None


class ResolvedAccount(NamedTuple):
    """What a sign-in resolved to: the account, and the tenant every session for it must carry.

    The tenant rides along because the caller is about to mint a session snapshot, and the
    snapshot — not the row — is what :class:`Principal` is built from on every later request.
    A session stamped with the *provider's* freshly-derived tenant instead of the account's
    stored one splits one person's data across two isolation boundaries (P0-1 of the linking
    review), which is the defect retired record 0069; current contract: ADR 0237 exists to remove.
    """

    user_id: str
    tenant_key: str | None


class AddressSuperseded(Exception):
    """This sign-in asserts an address that another account left behind.

    The address still points at the account that moved away from it, so it is not free; and it no
    longer resolves, because a recycled address reaching its previous holder's account is a takeover.
    A first sign-in under it therefore resolves nothing until an administrator decides, and nothing is
    touched. (ADR 0071 also raised this for a linked identity asserting another account's address;
    since ADR 0237 the identity wins there and the address simply stays its holder's.)

    Provisioning raises it for the neighbouring case: an operator naming an address that another
    account left behind. Same decision, same answer — an administrator releases the address
    (`release_address`) or picks a different one.

    The only refusal a human is meant to act on, and the only one that needs one.
    """


class UnverifiedIdentity(Exception):
    """A sign-in tried to reach an account by an address its issuer will not call verified.

    Linking is by address (retired record 0069; current contract: ADR 0237), so the issuer's assertion that
    this signer owns it is the entire basis of the match — an issuer that will not make that assertion may not
    use the
    address, whether to join an existing account, to claim a pre-created grant, or to open a new
    one. Its own type because the router answers it with something the person can act on, which is
    a different thing from a provider that simply failed.
    """


class ServiceAccountSignInRefused(UnverifiedIdentity):
    """A sign-in resolved to a service account (ADR 0220). A service account is not a person and nobody signs
    in as one; refused like an unverifiable sign-in, because the answer the person can act on is the
    same — there is no account here this sign-in may reach."""


class AccountLinkRequired(Exception):
    """A first sign-in through this identity asserts an address another account already uses (ADR 0237).

    Under retired record 0069; current contract: ADR 0237 it would have joined that account. It no longer
    does: two identities asserting one address are two statements by two issuers, and only the person — signed
    in the way they were
    before — or an operator may say they are one account. Nothing is written. The person signs in
    with the identity they already have and links this one, or an operator links it or grants the
    link (:meth:`AuthSessionStore.grant_link`).
    """


class IdentityIssuerMismatch(UnverifiedIdentity):
    """A linked ``(provider, subject)`` arrived under an issuer other than the one it is pinned to.

    A sign-in provider's name scopes its subjects, and an issuer's ``sub`` is unique only within that
    issuer — so a provider re-pointed at a different issuer could otherwise reach whichever accounts
    its subjects collide with. Refused like an unverifiable sign-in: there is no account this one may
    reach until an administrator decides the move was meant.
    """


class IdentityLinkRefused(Exception):
    """An explicit link or grant this store will not record; the message says why, for an operator."""


class LinkTargetMissing(IdentityLinkRefused):
    """The account an explicit link or grant names does not exist."""


#: ``users.kind`` — absent on a person's row, which reads as a person.
PERSON_KIND = "person"
SERVICE_ACCOUNT_KIND = "service_account"


def account_kind(row: dict | None) -> str:
    """The kind of account a ``users`` row is. Only a row that says nothing or says ``person`` is a
    person: any other value is refused every person path, so a kind this code does not know fails
    closed."""
    kind = row.get("kind") if row is not None else None
    return PERSON_KIND if kind in (None, PERSON_KIND) else SERVICE_ACCOUNT_KIND


def account_origin(row: dict | None) -> str | None:
    """How a service account row came to exist (ADR 0223): what it recorded, or ``unknown`` for one
    from before the field. ``None`` on a person, who has no origin to speak of. Never inferred."""
    if account_kind(row) != SERVICE_ACCOUNT_KIND:
        return None
    origin = (row or {}).get("origin")
    return origin if origin in ACCOUNT_ORIGINS else ORIGIN_UNKNOWN


def derived_roles(row: dict | None, now: datetime | None = None) -> list[str]:
    """The roles sign-in providers' group mappings derived for this account and that have not lapsed
    (ADR 0237), sorted. Empty for a row with none."""
    entries = (row or {}).get("group_roles") or {}
    if not entries:
        return []
    moment = now or now_utc()
    live: set[str] = set()
    for entry in entries.values():
        expires = entry.get("expires_at")
        if expires is not None and expires > moment:
            live.update(entry.get("roles", ()))
    return sorted(live)


def effective_roles(row: dict | None, now: datetime | None = None) -> list[str]:
    """What admitting a caller reads: the operator-assigned roles, plus any live derived ones.

    A row with no derived roles answers its ``roles`` exactly as stored, so nothing about an account
    that never signed in through a mapped provider changes. An operator's record in
    ``permissions/account_access`` still replaces the whole answer downstream (ADR 0222).
    """
    assigned = list((row or {}).get("roles", []))
    derived = derived_roles(row, now)
    if not derived:
        return assigned
    return sorted(set(assigned) | set(derived))


def new_account_id() -> str:
    """A fresh opaque account id.

    Opaque, and *allocated* rather than derived, which is the whole point of ADR 0071. v2 derived
    the id from the address so that linking needed no lookup — and paid for it the first time an
    issuer changed someone's address: the derivation moved, so the person forked into a second
    account with a second tenant. An id that is never a function of anything mutable cannot do
    that. The address is looked up instead (``addresses``), which is one point read.

    Prefixed because this value travels a long way from here — ``owner_user_id`` on a turn, a
    share's ``grantee_user_id``, a launcher relay path — and an unprefixed hex blob in a log is
    indistinguishable from every other unprefixed hex blob.
    """
    return f"acct_{secrets.token_hex(16)}"


def _directory_row(user_id: str, row: dict, *, email_verified: bool | None) -> dict:
    """The stored account row projected onto the directory shape the launcher is answered with.

    A projection, not ``{**row}``. The three places that answer with an account all go through
    here, and every one of them is relayed by the launcher to a browser — so a column added to
    ``users`` later reaches the wire the moment it is written, unless the shape is stated somewhere
    it has to be edited deliberately. The route's ``response_model`` filters unknown fields today,
    which makes this a footgun rather than a leak; the footgun is what the ``credentials`` table
    was split off to disarm, and it belongs disarmed at the store as well.

    Field for field, this is ``AdminUserResponse`` (`router.py`); the two are edited together.
    """
    return {
        "user_id": user_id,
        "email": row.get("email"),
        "name": row.get("name"),
        "picture": row.get("picture"),
        "provider": row.get("provider"),
        "tenant_key": row.get("tenant_key"),
        "roles": list(row.get("roles", [])),
        "disabled": bool(row.get("disabled")),
        "pending": bool(row.get("pending")),
        "email_verified": email_verified,
        # What a sign-in provider's group mapping derived and has not lapsed (ADR 0237), apart from
        # the operator-assigned `roles` above — so the console can say where a role came from.
        "group_roles": derived_roles(row),
        # A service account (ADR 0220) is listed with the people, marked, so an operator can see
        # and change its roles where they change anyone's — and can tell it is nobody's sign-in.
        "kind": account_kind(row),
        "origin": account_origin(row),
        "origin_source": row.get("origin_source"),
    }


#: The longest an operator's link grant may wait to be spent (ADR 0237). A grant is a standing
#: permission for whoever next proves an address through a provider; a bound keeps one forgotten in a
#: drawer from becoming a way in a year later.
MAX_LINK_GRANT_AGE = timedelta(days=30)

#: A provider name for a location's identity ends with this (``slack-location``): the one spelling rule
#: that keeps a person's link and a location's assignment from ever writing the same identity row.
LOCATION_PROVIDER_SUFFIX = "-location"
#: The identity a service account's unique name is held under, ``<tenant>:<name>``. Nothing resolves a
#: principal through it: it does not end in the suffix above.
SERVICE_ACCOUNT_PROVIDER = "service-account"


def canonical_issuer(issuer: str | None) -> str | None:
    """One spelling per issuer, for pinning an identity to it (ADR 0237).

    Verification compares ``iss`` exactly against the spellings a provider accepts, and some accept
    more than one of their own name — Google mints ``https://accounts.google.com`` and the bare
    ``accounts.google.com``. The pin must not tell those apart, or a person whose next token carries
    the other spelling is refused as if the provider had moved. A scheme-less issuer is read as
    ``https://`` and a trailing slash dropped; nothing else is folded, so two issuers stay two.
    """
    if not issuer or not issuer.strip():
        return None
    value = issuer.strip().rstrip("/")
    return value if "://" in value else f"https://{value}"


def _check_linkable_identity(provider: str, subject: str) -> None:
    if not provider or not subject or any(ch.isspace() or ord(ch) < 0x20 for ch in provider + subject):
        raise IdentityLinkRefused("An identity is a provider name and that provider's subject.")
    if provider.endswith(LOCATION_PROVIDER_SUFFIX) or provider == SERVICE_ACCOUNT_PROVIDER:
        raise IdentityLinkRefused("A location or service-account identity is assigned, never linked to a person.")


def _identity_view(provider: str, subject: str, row: dict) -> dict:
    """An ``identities`` row as an operator reads it — a stated shape, for the reason
    :func:`_directory_row` gives."""
    return {
        "provider": provider,
        "subject": subject,
        "issuer": row.get("issuer"),
        "email": row.get("email"),
        "method": row.get("method"),
        "linked_by": row.get("linked_by"),
        "linked_at": row.get("linked_at"),
    }


def _grant_view(provider: str, address: str, row: dict) -> dict:
    return {
        "provider": provider,
        "address": address,
        "user_id": row.get("user_id"),
        "created_by": row.get("created_by"),
        "created_at": row.get("created_at"),
        "expires_at": row.get("expires_at"),
    }


#: Ceiling on one unfiltered directory listing. Deliberately far above any directory an operator
#: would page through by eye — it is a backstop against an unbounded read, not a page size, and the
#: route says when it bites (#268).
DIRECTORY_LIMIT = 5_000


class AuthSessionStore(SessionStore):
    def __init__(self, db: Database, *, user_model: type[User] = User) -> None:
        """A store over ``db`` whose sessions come back as ``user_model``.

        ``user_model`` is what ``auth(user_model=...)`` declared: a session row keeps whatever the
        factory's model dumped, and this is the type it is read back as. The default restores the
        plain :class:`~rb2.auth.types.User`, which is also what a row written by a provider that
        knows no app model (the password login) validates as — so an app model's extra fields
        must have defaults.
        """
        self.db = db
        self._user_model = user_model

    # --- session CRUD -----------------------------------------------------------------------

    async def create_session(self, session: Session) -> str:
        await self.db.awrite(lambda txn: self._create_session_in(txn, session), AUTH.module_id)
        return session.session_id

    async def get_session(self, session_id: str) -> Session | None:
        return await self.db.aread(lambda view: self._get_session_in(view, session_id))

    async def delete_session(self, session_id: str) -> bool:
        return await self.db.awrite(lambda txn: self._delete_session_in(txn, session_id), AUTH.module_id)

    # --- OAuth2 pending states — durable, so multi-worker/restart safe --------------------------

    async def save_oauth_state(
        self,
        state: str,
        return_to: str | None = None,
        code_verifier: str | None = None,
        nonce: str | None = None,
    ) -> None:
        """Park what the callback will need, against the one-time state that identifies it.

        ``code_verifier`` is the PKCE secret (RFC 7636): the authorization request carries only its
        SHA-256 hash, and the token exchange presents this. It lives here, server-side, beside the
        state — never in the browser — which is what makes an intercepted authorization code
        unusable by anyone but the caller who started the flow.

        ``nonce`` is the OIDC one (Core §3.1.2.1): the authorization request carries it in the
        clear, the issuer copies it into the ID token, and the callback refuses a token carrying any
        other value. Stored here for the same reason as the verifier — it is the *server's* memory of
        which flow this is, and a value the browser could substitute would bind nothing.
        """
        expires_at = now_utc() + timedelta(minutes=_STATE_TTL_MINUTES)
        await self.db.awrite(
            lambda txn: txn.put(
                OAUTH_STATES,
                (state,),
                {
                    "return_to": return_to,
                    "expires_at": expires_at,
                    "code_verifier": code_verifier,
                    "nonce": nonce,
                },
            ),
            AUTH.module_id,
        )

    async def consume_oauth_state(self, state: str) -> ConsumedState:
        return await self.db.awrite(lambda txn: self._consume_oauth_state_in(txn, state), AUTH.module_id)

    async def upsert_user(
        self,
        *,
        email: str | None,
        name: str,
        picture: str | None = None,
        hd: str | None = None,
        provider: str | None = None,
        tenant_key: str | None = None,
        email_verified: bool | None = None,
        subject: str | None = None,
        issuer: str | None = None,
        group_roles: tuple[str, ...] | None = None,
        group_roles_max_age: timedelta | None = None,
    ) -> ResolvedAccount:
        """Resolve this sign-in to one account and refresh it.

        The caller proposes no id. Under ADR 0071 an account id is allocated, never derived, so
        there is nothing for a caller to compute — the store resolves the identity and the address
        and answers with the account both agree on. Both halves of the answer matter: the id,
        because the session snapshot must name the account the directory actually holds; and the
        tenant, because it is the account's stored one and never the one this provider would
        derive today.
        """
        return await self.db.awrite(
            lambda txn: self._upsert_user_in(
                txn,
                email,
                name,
                picture,
                hd,
                provider,
                tenant_key,
                email_verified,
                subject,
                issuer=issuer,
                group_roles=group_roles,
                group_roles_max_age=group_roles_max_age,
            ),
            AUTH.module_id,
        )

    async def create_pending_user(
        self,
        *,
        email: str,
        name: str,
        roles: list[str],
    ) -> dict | None:
        """Pre-create a directory row for someone who has never signed in, or ``None`` if this
        address is already in the directory.

        This is how an operator grants access ahead of time. It is a real account — so it lists,
        edits, replicates and erases exactly like any other — with the address recorded against it,
        and it is *claimed* by :meth:`upsert_user` the first time that address authenticates
        through **any** provider that verifies it (retired record 0069; current contract: ADR 0237), which is
        where the roles set here become live.

        The address is deliberately written **unverified**: nobody has proved they own it yet. That
        is what keeps :meth:`get_user_by_email` from resolving it, so typing an address here can
        never widen a conversation share to whoever eventually claims it.
        """
        return await self.db.awrite(lambda txn: self._create_pending_user_in(txn, email, name, roles), AUTH.module_id)

    async def get_user_by_email(self, email: str) -> DirectoryUser | None:
        """Resolve a grantee by email, so a share can name the account behind it (ADR 0017).

        Two point reads since ADR 0071 — the address row names the account, the account row
        carries the profile. Only a *verified*, current address on a non-pending account resolves:
        a share may widen access to a proven address only, so anything else is ``None``, and the
        caller parks a *pending share* on the address instead — claimed on that address's first
        verified sign-in."""
        return await self.db.aread(lambda view: self._get_user_by_email_in(view, email))

    async def get_users_by_ids(self, user_ids: list[str]) -> dict[str, DirectoryUser]:
        """Resolve several user ids to their directory identities at once (name/email for display),
        keyed by id. Used to render a conversation's grantee list without an N+1 lookup; ids with no
        row are simply absent from the result (the caller degrades to showing the raw id)."""
        return await self.db.aread(lambda view: self._get_users_by_ids_in(view, user_ids))

    async def get_account(self, user_id: str) -> dict | None:
        """The account row ``user_id`` names, or ``None``.

        Exists so a caller holding an *id* can ask what address it carries — the reverse of
        :meth:`account_for_address`, and needed because the two are no longer the same string.
        """
        return await self.db.aread(lambda view: view.get(USERS, (user_id,)))

    async def account_for_address(self, address: str) -> str | None:
        """The account an address currently names, or ``None``.

        The lookup that replaced deriving an id from the address (ADR 0071). ``None`` covers three
        different things a caller need not distinguish: nobody holds it, it is malformed, or its
        holder has moved on and left it superseded — none of which may resolve to an account.
        """
        normalized = normalize_email(address) if address else ""
        if not normalized:
            return None
        return await self.db.aread(lambda view: self._account_for_address_in(view, normalized))

    async def account_tenant(self, user_id: str) -> str | None:
        """The tenant stamped on ``user_id``'s account row, or ``None`` for no row / not stamped.

        The password login's half of P0-1: a session must carry the account's stored tenant, and
        unlike the OAuth path — which gets it back from :meth:`upsert_user` — a password login
        touches no profile row and has to ask.
        """
        row = await self.db.aread(lambda view: view.get(USERS, (user_id,)))
        return row.get("tenant_key") if row is not None else None

    async def get_user_access(self, user_id: str) -> tuple[list[str], bool]:
        roles, disabled, _kind = await self.get_account_access(user_id)
        return roles, disabled

    async def record_launcher_person(
        self, *, user_id: str, tenant_key: str, email: str | None, email_verified: bool
    ) -> None:
        """Record an already authenticated launcher's account, retaining its assigned id.

        This is the no-login-hook mode: the launcher owns the account and its id. Never
        join by address or overwrite an operator's existing account state.
        """

        def write(txn: WriteView) -> None:
            if txn.get(USERS, (user_id,)) is not None:
                return
            address = normalize_email(email) if email else None
            held = txn.get(ADDRESSES, (address,)) if address else None
            if held is not None and held.get("user_id") != user_id:
                raise IdentityLinkRefused("This address belongs to another application account.")
            now = now_utc()
            txn.put(
                USERS,
                (user_id,),
                {
                    "email": address,
                    "name": address or user_id,
                    "provider": "launcher",
                    "tenant_key": tenant_key,
                    "created_at": now,
                    "updated_at": now,
                    "roles": [],
                    "disabled": False,
                },
            )
            if address:
                txn.put(
                    ADDRESSES,
                    (address,),
                    {
                        "user_id": user_id,
                        "is_primary": True,
                        "verified_at": now if email_verified else None,
                        "superseded_at": None,
                    },
                )

        await self.db.awrite(write, AUTH.module_id)

    async def get_account_access(self, user_id: str) -> tuple[list[str], bool, str]:
        """``(roles, disabled, kind)`` of one account — what admitting a caller reads; an unknown
        account is a roleless, enabled person, as before kinds existed."""
        row = await self.db.aread(lambda view: view.get(USERS, (user_id,)))
        if row is None:
            return ([], False, PERSON_KIND)
        # The assigned roles plus whatever a group mapping derived and has not lapsed (ADR 0237).
        return (effective_roles(row), bool(row.get("disabled")), account_kind(row))

    async def list_users(self, *, limit: int = DIRECTORY_LIMIT) -> tuple[list[dict], bool]:
        """Project-local user directory for the launcher's admin console, and whether it was capped.

        Bounded because this is an unfiltered table read with no pagination behind it: every row is
        decoded, buffered, serialized, relayed by the launcher and parsed by a browser. A directory
        large enough to matter would do all of that on one request.

        The cap is reported rather than hidden. A prefix presented as the whole directory is the
        failure that matters here — an operator scanning for a user who is past the cap concludes
        they are not in the project. See #268 for real pagination.
        """

        def read(view: ReadView) -> tuple[list[dict], bool]:
            rows: list[dict] = []
            for key, row in view.prefix(USERS):
                if len(rows) >= limit:
                    return (rows, True)
                rows.append(
                    _directory_row(
                        key[0],
                        row,
                        # From the address row, not a copy on the account: one place decides
                        # whether an address is proven, so a profile refresh cannot contradict it.
                        email_verified=AuthSessionStore._address_verified_in(view, row.get("email")),
                    )
                )
            return (rows, False)

        return await self.db.aread(read)

    async def update_user_access(self, user_id: str, *, roles: list[str], disabled: bool) -> dict | None:
        """Set an account's project-local access.

        No longer the place a recycled address is resolved: that lever used to ride along here and
        unlinked every identity on the row as a side effect. It is :meth:`release_address` now,
        because releasing an address and changing someone's roles are not one decision (ADR 0071).
        """
        return await self.db.awrite(
            lambda txn: self._update_user_access_in(txn, user_id, roles, disabled),
            AUTH.module_id,
        )

    async def release_address(self, address: str) -> str | None:
        """Detach ``address`` from the account holding it; answer which account that was.

        The administrator's answer when an issuer has genuinely recycled an address to a different
        person. A release, never a transfer — the address becomes free and the next verified
        sign-in under it opens a new account, while the previous holder keeps everything.
        """
        return await self.db.awrite(lambda txn: self._release_address_in(txn, address), AUTH.module_id)

    # --- linked identities: the explicit operations (ADR 0237) ----------------------------------

    async def identities_of(self, user_id: str) -> list[dict]:
        """Every identity that proves ``user_id``, as an operator reads them: provider, subject and
        the record of how each was linked. Empty for an account with none (or none at all)."""
        return await self.db.aread(lambda view: self._identities_of_in(view, user_id))

    async def link_identity(
        self,
        user_id: str,
        *,
        provider: str,
        subject: str,
        issuer: str | None = None,
        email: str | None = None,
        method: str = "admin",
        linked_by: str | None = None,
    ) -> dict:
        """Record that ``(provider, subject)`` proves ``user_id`` — the deliberate link (ADR 0237).

        For a caller that has already authorized it: an operator, or a flow in which the person proved
        both halves in one authenticated act. No address is compared and none is recorded: the link
        *is* the decision, which is the point of having one. A subject already proving this account is
        answered as it is; one proving a different account is refused and never moved
        (:class:`IdentityLinkRefused`). Answers the identity as :meth:`identities_of` lists it.
        """
        return await self.db.awrite(
            lambda txn: self._link_identity_explicit_in(
                txn, user_id, provider, subject, issuer=issuer, email=email, method=method, linked_by=linked_by
            ),
            AUTH.module_id,
        )

    async def rekey_identity(self, *, provider: str, previous_subject: str, subject: str, issuer: str | None) -> None:
        """Move an identity between two subjects the launcher verified in one issuer's token.

        Keep the account and its application key. End sessions carrying the old subject so unlinking
        the new identity cannot leave an earlier session alive. A repeat sign-in is a no-op.
        """
        _check_linkable_identity(provider, previous_subject)
        _check_linkable_identity(provider, subject)
        if previous_subject == subject:
            return

        def write(txn: WriteView) -> None:
            old = txn.get(IDENTITIES, (provider, previous_subject))
            if old is None:
                return
            verified_issuer = canonical_issuer(issuer)
            if not verified_issuer or canonical_issuer(old.get("issuer")) not in (None, verified_issuer):
                raise IdentityLinkRefused("This identity belongs to a different issuer.")
            current = txn.get(IDENTITIES, (provider, subject))
            if current is not None:
                if current["user_id"] != old["user_id"]:
                    raise IdentityLinkRefused("The new subject already proves a different account.")
                if canonical_issuer(current.get("issuer")) not in (None, verified_issuer):
                    raise IdentityLinkRefused("This identity belongs to a different issuer.")
            self._unlink_identity_in(txn, old["user_id"], provider, previous_subject)
            txn.put(IDENTITIES, (provider, subject), {**(current or old), "issuer": verified_issuer})

        await self.db.awrite(write, AUTH.module_id)

    async def bind_application_account(self, user_id: str, account_id: str) -> None:
        """Remember the application's stable key so console controls address the same account."""

        def write(txn: WriteView) -> None:
            row = txn.get(USERS, (user_id,))
            if row is None:
                raise IdentityLinkRefused("This account no longer exists.")
            if row.get("application_account_id", account_id) != account_id:
                raise IdentityLinkRefused("This sign-in would change the application account.")
            if any(
                key != (user_id,) and other.get("application_account_id") == account_id
                for key, other in txn.prefix(USERS)
            ):
                raise IdentityLinkRefused("This application account already belongs to another user.")
            txn.put(USERS, (user_id,), {**row, "application_account_id": account_id})

        await self.db.awrite(write, AUTH.module_id)

    async def resolve_account_key(self, key: str) -> str:
        """Resolve an auth id or a recorded application key without ever comparing addresses."""

        def read(view: ReadView) -> str:
            matches = {
                user_id
                for (user_id,), row in view.prefix(USERS)
                if user_id == key or row.get("application_account_id") == key
            }
            if not matches:
                raise LinkTargetMissing("Unknown account; sign in once to record its application key.")
            if len(matches) != 1:
                raise IdentityLinkRefused("This account key is ambiguous.")
            return matches.pop()

        return await self.db.aread(read)

    async def link_from_session(
        self,
        session_id: str,
        *,
        provider: str,
        subject: str,
        issuer: str | None,
        email: str,
    ) -> dict:
        """Link only while the session and its account still exist, in the same transaction."""

        def write(txn: WriteView) -> dict:
            session = self._get_session_in(txn, session_id)
            if session is None:
                raise IdentityLinkRefused("Sign in again before linking an account.")
            user_id = session.user.user_id
            account = txn.get(USERS, (user_id,))
            if account is None or account.get("disabled"):
                raise IdentityLinkRefused("This account is no longer admitted.")
            credential = txn.get(CREDENTIALS, (user_id,))
            if session.provider == "password" and credential and credential.get("must_change_password"):
                raise IdentityLinkRefused("Change your password before linking an account.")
            return self._link_identity_explicit_in(
                txn,
                user_id,
                provider,
                subject,
                issuer=issuer,
                email=email,
                method="self",
                linked_by=user_id,
            )

        return await self.db.awrite(write, AUTH.module_id)

    async def unlink_identity(self, user_id: str, *, provider: str, subject: str) -> bool:
        """Forget that ``(provider, subject)`` proves ``user_id``, and end the sessions it opened.

        The revocation of one way in: the account, its history, its other identities and its roles
        stay. Sessions minted by a sign-in through this identity go in the same transaction — an
        unlinked identity that kept its live session would still be in. ``False`` when this subject
        does not prove this account. Unlinking an account's last identity is allowed: it is an
        operator's way of saying nobody signs in as this account until it is linked again.
        """
        return await self.db.awrite(
            lambda txn: self._unlink_identity_in(txn, user_id, provider, subject), AUTH.module_id
        )

    async def grant_link(
        self,
        user_id: str,
        *,
        provider: str,
        address: str,
        expires_in: timedelta = timedelta(days=7),
        created_by: str | None = None,
    ) -> dict:
        """Let the next verified sign-in through ``provider`` asserting ``address`` link to ``user_id``.

        The operator's authorized operation for the case linking by address used to cover: a person
        whose first sign-in through a provider would otherwise be refused (:class:`AccountLinkRequired`)
        or open a second account — a move between issuers, a second issuer for one organisation. Spent
        by the sign-in it admits; expires unspent. A newer grant for the same provider and address
        replaces the older one. It never moves an identity already linked elsewhere: a linked identity
        resolves before any grant is read.
        """
        return await self.db.awrite(
            lambda txn: self._grant_link_in(txn, user_id, provider, address, expires_in, created_by),
            AUTH.module_id,
        )

    async def withdraw_link_grant(self, *, provider: str, address: str) -> bool:
        """Withdraw an unspent link grant; ``False`` when there is none."""
        normalized = normalize_email(address) if address else ""

        def write(txn: WriteView) -> bool:
            if not normalized or txn.get(LINK_GRANTS, (provider, normalized)) is None:
                return False
            txn.delete(LINK_GRANTS, (provider, normalized))
            return True

        return await self.db.awrite(write, AUTH.module_id)

    async def link_grants_of(self, user_id: str) -> list[dict]:
        """The unspent, unexpired link grants naming ``user_id``."""

        def read(view: ReadView) -> list[dict]:
            now = now_utc()
            return [
                _grant_view(provider, address, row)
                for (provider, address), row in view.prefix(LINK_GRANTS)
                if row.get("user_id") == user_id and row["expires_at"] > now
            ]

        return await self.db.aread(read)

    async def delete_user(self, user_id: str) -> dict | None:
        """Remove an account from this project's directory; answer the row that was removed.

        What an operator means by "delete this user" is *this project no longer admits them*: the
        account row, every address that named it, every identity that proved it, the password and
        every live session go, so nothing they hold can sign in and nothing an operator granted
        remains. ``None`` when there is no such account, which the route answers as a 404.

        **Their history stays.** Conversations, turns and spend are the project's operational
        record, not the account's property, and they name the account by an id that outlives it
        (ADR 0071). Erasing what somebody did is a separate, deliberate operation with its own
        contract (ADR 0063) — one that a button in a user list must not perform by implication.

        **The addresses are released, not held.** An address whose account is gone is free, and the
        next verified sign-in under it opens a *new* account: the same rule
        :meth:`release_address` states, applied to every address at once. Deleting and re-inviting
        somebody therefore gives them a new account id, and their old conversations stay under the
        old one — which is the honest outcome, and the reason this is not an undo.
        """
        return await self.db.awrite(lambda txn: self._delete_user_in(txn, user_id), AUTH.module_id)

    # --- local password credentials ----------------------------------------------------------

    async def get_credential(self, user_id: str) -> Credential | None:
        """The local account's stored secret, or ``None`` if this id has no local credential.

        The only read of ``auth/credentials`` in the package. Every other read path — ``list_users``,
        ``get_user_access``, the directory lookups — goes to ``auth/users`` and therefore cannot
        carry a hash even by mistake, which is the whole reason the two are separate tables.
        """
        return await self.db.aread(lambda view: self._get_credential_in(view, user_id))

    async def set_password(
        self, address: str, *, username: str, password_hash: str, must_change_password: bool
    ) -> None:
        """Create-or-replace a local credential; create or adopt the account as needed.

        Four cases, because a reset lands on whatever account the address already names:

        - **No account**: create one, with this address verified — the operator naming it is the
          assertion — and the local user as its own tenant.
        - **A pending account**: *adopt* it, exactly as a first sign-in would — clear ``pending``,
          stamp the address verified, link the ``password`` identity. Leaving it pending stranded
          an account that could sign in but that no share could resolve.
        - **A superseded address**: refuse. Its holder moved away and still owns it; stapling a
          credential on would hand whoever the issuer recycled it to the previous holder's
          account. An administrator releases it first (:meth:`release_address`).
        - **Any other account**: leave the profile untouched and only set the credential — a reset
          changes the secret and nothing else.
        """

        def write(txn: WriteView) -> None:
            normalized = normalize_email(address)
            held = txn.get(ADDRESSES, (normalized,)) if normalized else None
            if held is not None and held.get("superseded_at") is not None:
                raise AddressSuperseded(
                    f"{normalized} was left behind by another account and still belongs to it; "
                    f"release the address before provisioning a new holder"
                )
            user_id = self._account_for_address_in(txn, normalized)
            existing = txn.get(USERS, (user_id,)) if user_id is not None else None
            if existing is None or existing.get("pending"):
                resolved = self._upsert_user_in(
                    txn,
                    normalized,
                    username,
                    None,  # picture
                    None,  # hd — the Google Workspace claim; meaningless here
                    PASSWORD_PROVIDER,
                    # A local user is their own tenant, and `_upsert_user_in` names that tenant by
                    # the account id it allocates — the isolating answer, and one that cannot move
                    # when the address does. A pending grant keeps whatever it already has.
                    None,
                    True,  # the operator asserted this address by provisioning it
                    subject=normalized,
                )
                user_id = resolved.user_id
            self._set_credential_in(txn, user_id, username, password_hash, must_change_password)

        await self.db.awrite(write, AUTH.module_id)

    async def create_local_user(
        self, address: str, *, username: str, password_hash: str, roles: list[str], must_change_password: bool
    ) -> dict | None:
        """Create a local account *and* its roles in one transaction, or ``None`` if taken.

        The create-shaped sibling of :meth:`set_password`, which is deliberately create-or-replace so
        an administrator can reset a forgotten password. "Add a user" must not silently reset an
        existing one, so this refuses instead — and it is the difference between a 201 and a 409 on
        the console's form.

        Roles are written in the same transaction rather than by a following ``update_user_access``:
        a local account that exists but has not got the roles the operator asked for is a wrong
        answer, and a second call is a second chance to fail between them.
        """

        def write(txn: WriteView) -> dict | None:
            normalized = normalize_email(address)
            row = txn.get(ADDRESSES, (normalized,)) if normalized else None
            if row is not None and row.get("superseded_at") is not None:
                raise AddressSuperseded(
                    f"{normalized} was left behind by another account and still belongs to it; "
                    f"release the address before provisioning a new holder"
                )
            held = self._account_for_address_in(txn, normalized)
            existing = txn.get(USERS, (held,)) if held is not None else None
            # A *pending* account is not "taken": an operator pre-granted this address and is now
            # giving it a password, which is the same person. Any other account holding it is a
            # refusal — "add a user" must not silently reset someone's secret.
            if existing is not None and not existing.get("pending"):
                return None
            resolved = self._upsert_user_in(
                txn,
                normalized,
                username,
                None,  # picture
                None,  # hd — the Google Workspace claim; meaningless here
                PASSWORD_PROVIDER,
                # A local user is their own tenant, exactly as `set_password` decides it — named
                # by the allocated account id, not by the address.
                None,
                # The operator asserted this address by creating an account with a credential on
                # it. That is what makes it verified, and it is what lets a redirect provider
                # later link to this account — that provider still has to verify it independently.
                True,
                subject=normalized,
            )
            self._set_credential_in(txn, resolved.user_id, username, password_hash, must_change_password)
            return self._update_user_access_in(txn, resolved.user_id, roles, disabled=False)

        return await self.db.awrite(write, AUTH.module_id)

    async def replace_password(self, user_id: str, *, password_hash: str) -> bool:
        """The self-service change: a new secret, chosen by the user. ``False`` if no such account.

        Clears ``must_change_password`` unconditionally — choosing a new password *is* satisfying
        the forced change, and leaving the flag for the caller to pass would make "changed the
        password but stayed locked into the change screen" a reachable state.

        Never creates. Unlike :meth:`set_password` this must not bring a row into existence: it runs
        for an already-authenticated caller, so a missing row means the account was removed while
        the request was in flight, and resurrecting it would undo the removal.
        """
        return await self.db.awrite(
            lambda txn: self._replace_credential_in(txn, user_id, password_hash, must_change_password=False),
            AUTH.module_id,
        )

    async def upgrade_password_hash(self, user_id: str, *, password_hash: str) -> bool:
        """Re-store the *same* secret under stronger argon2 parameters. ``False`` if no such account.

        Separate from :meth:`replace_password` because it is a different event: nothing the user
        knows changed, so this must not clear ``must_change_password`` — a user who has not yet
        chosen their own password would otherwise be let past the change screen by the mere act of
        the deployment raising its cost factors.
        """
        return await self.db.awrite(
            lambda txn: self._replace_credential_in(txn, user_id, password_hash, must_change_password=None),
            AUTH.module_id,
        )

    async def cleanup_expired(self) -> None:
        await self.db.awrite(self._cleanup_expired_in, AUTH.module_id)

    # --- transaction bodies (run inside one write txn / read snapshot) -------------------------

    @staticmethod
    def _create_session_in(txn: WriteView, session: Session) -> None:
        txn.put(
            SESSIONS,
            (session.session_id,),
            {
                "user_id": session.user.user_id,
                "user_data": session.user.model_dump(mode="json"),
                "provider": session.provider,
                "oauth_token": session.oauth_token,
                "token_type": session.token_type,
                "created_at": session.created_at,
                "expires_at": session.expires_at,
            },
        )
        txn.put(SESSIONS_BY_EXPIRY, (to_ms(session.expires_at), session.session_id), {})

    def _get_session_in(self, view: ReadView, session_id: str) -> Session | None:
        row = view.get(SESSIONS, (session_id,))
        if row is None or row["expires_at"] <= now_utc():
            return None
        return Session(
            session_id=session_id,
            user=self._user_model.model_validate(row["user_data"]),
            provider=row["provider"],
            oauth_token=row["oauth_token"],
            token_type=row["token_type"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )

    @staticmethod
    def _delete_session_in(txn: WriteView, session_id: str) -> bool:
        row = txn.get(SESSIONS, (session_id,))
        if row is None:
            return False
        txn.delete(SESSIONS, (session_id,))
        txn.delete(SESSIONS_BY_EXPIRY, (to_ms(row["expires_at"]), session_id))
        return True

    @staticmethod
    def _consume_oauth_state_in(txn: WriteView, state: str) -> ConsumedState:
        """Consume-once: get + expiry check + delete in the one write transaction, so two
        concurrent callbacks presenting the same state cannot both succeed."""
        row = txn.get(OAUTH_STATES, (state,))
        if row is None:
            return ConsumedState(False, None, None, None)
        txn.delete(OAUTH_STATES, (state,))
        if row["expires_at"] <= now_utc():
            return ConsumedState(False, None, None, None)
        return ConsumedState(True, row.get("return_to"), row.get("code_verifier"), row.get("nonce"))

    @staticmethod
    def _upsert_user_in(  # noqa: PLR0912, PLR0913, PLR0915 — one resolution, stated in one place
        txn: WriteView,
        email: str | None,
        name: str,
        picture: str | None,
        hd: str | None,
        provider: str | None,
        tenant_key: str | None,
        email_verified: bool | None,
        subject: str | None = None,
        *,
        issuer: str | None = None,
        group_roles: tuple[str, ...] | None = None,
        group_roles_max_age: timedelta | None = None,
    ) -> ResolvedAccount:
        """Resolve this sign-in to *one* account, linking only what an operator authorized, and
        refresh the profile.

        **The linked identity is the only thing that reaches an existing account** (ADR 0237). An
        address is an attribute of an account, recorded so people can be found and shares resolved —
        never a key that joins a second identity to someone's account:

        =================  =======================================  =================================
        ``(provider,sub)`` asserted (verified) address              outcome
        =================  =======================================  =================================
        account A          anything                                 account A; the address is recorded
                                                                    against A when nobody else holds it
        no row             a live link grant names an account       that account; the grant is spent
        no row             held by an operator's pending account    that account (the grant row claim)
        no row             held by any other account                :class:`AccountLinkRequired`
        no row             superseded (its holder moved away)       :class:`AddressSuperseded`
        no row             nobody holds it                          a new account
        =================  =======================================  =================================

        The middle rows are the *authorized operations*: an operator either pre-created the account
        for that address (``create_pending_user``) or granted this provider's sign-in under that
        address a link to a named account (``grant_link``). Everything else that would once have
        joined by address — "password on Monday, Google on Tuesday", two issuers asserting one
        address — is refused with a reason the person can act on, and nothing is written. Linking a
        second identity is a deliberate act: :meth:`link_identity`, a grant, or a channel's account
        link (ADR 0186).

        A linked identity asserting an address another account holds is no longer refused (ADR 0071's
        disagreement row): the address could only ever have *chosen* between accounts, and it no
        longer chooses. The identity wins, the address stays its holder's, and neither account moves.

        **The issuer is pinned.** An identity row records the ``iss`` it was first seen under; a
        sign-in naming the same ``(provider, subject)`` under a different issuer is refused
        (:class:`IdentityIssuerMismatch`) rather than handed the account its subject collides with. A
        row from before the field adopts the issuer of its next sign-in.

        **Only a provider-asserted-verified address participates**, as before (ADR 0071): an
        unverified sign-in rides its linked identity and records nothing, and cannot open an account.
        A **superseded** address resolves to nobody. ``tenant_key`` is written only when the account
        is created (ADR 0045).

        ``group_roles`` is what this provider's group mapping derived at this sign-in, with
        ``group_roles_max_age`` how long it holds without a refresh; ``None`` for a provider without a
        mapping, which leaves whatever an earlier sign-in derived alone. An empty tuple clears this
        provider's derived roles. Operator-assigned ``roles`` are never written here.
        """
        now = now_utc()
        asserted = normalize_email(email) if email else None
        verified = bool(email_verified)
        issuer = canonical_issuer(issuer)

        identity_row = txn.get(IDENTITIES, (provider, subject)) if provider and subject else None
        linked = identity_row["user_id"] if identity_row is not None else None
        pinned = canonical_issuer(identity_row.get("issuer")) if identity_row is not None else None
        if identity_row is not None and issuer and pinned not in (None, issuer):
            raise IdentityIssuerMismatch(
                f"{provider} subject is pinned to another issuer; an administrator has to decide whether "
                f"this provider was meant to move"
            )

        # How a new identity row came to be, for the record on it. `None` when nothing is linked here.
        method: str | None = None
        if linked is not None:
            user_id = linked
        else:
            if provider and not verified:
                # Masked in the message, not just at the log site: this string is rendered into the
                # agent's log *and* handed back as `error_message`, and that log is the one the console
                # serves to every authenticated role. The signer already knows their own address.
                raise UnverifiedIdentity(
                    f"{provider} did not verify {mask_email(email)}, so this sign-in cannot reach an account"
                )
            held = txn.get(ADDRESSES, (asserted,)) if asserted else None
            grant = txn.get(LINK_GRANTS, (provider, asserted)) if provider and asserted and verified else None
            if grant is not None and grant["expires_at"] <= now:
                txn.delete(LINK_GRANTS, (provider, asserted))
                grant = None
            if grant is not None and txn.get(USERS, (grant["user_id"],)) is not None:
                # An operator named this provider, this address and this account. Spent by the sign-in
                # it admits, whoever holds the address: the grant is the decision, the address only
                # how the operator recognised the person.
                user_id = grant["user_id"]
                method = "grant"
                txn.delete(LINK_GRANTS, (provider, asserted))
            elif held is not None:
                if held.get("superseded_at") is not None:
                    # Its holder moved away and left it behind. Creating here would mint an account the
                    # address cannot be attached to; attaching would hand a recycled address the previous
                    # holder's account. An administrator releases it first.
                    raise AddressSuperseded(
                        f"{mask_email(asserted)} belongs to an account that has moved away from it; an "
                        f"administrator has to release the address before anyone else can use it"
                    )
                holder = txn.get(USERS, (held["user_id"],))
                if holder is not None and (holder.get("pending") or (provider is None and verified)):
                    # An operator's pre-created account (`create_pending_user`), or the store's own
                    # provisioning path naming an address it vouches for. Either way an operator decided.
                    user_id = held["user_id"]
                    method = "grant"
                else:
                    raise AccountLinkRequired(
                        f"an account here already uses {mask_email(asserted)}; sign in the way you did "
                        f"before and link {provider or 'this sign-in'} from there, or ask an administrator "
                        f"to link it"
                    )
            else:
                user_id = new_account_id()
                method = "sign_in"

        existing = txn.get(USERS, (user_id,))
        if account_kind(existing) == SERVICE_ACCOUNT_KIND:
            # A sign-in reaching a service account by a location's identity row: whatever issuer is named
            # like a location provider, nobody signs in as a service account (ADR 0220).
            raise ServiceAccountSignInRefused("that identity belongs to a service account, which nobody signs in as")

        # Who may write an address row, and why the cases differ:
        #
        # - A **verified** assertion records it, when it is free or already this account's. What it
        #   retires is decided per identity: only an address *this identity* asserted before, so one
        #   provider renaming someone never supersedes the address another provider asserts.
        # - A **provider-less** call is the store's own provisioning path, which vouches for the
        #   address itself — it records one, unverified, but never retires anything.
        # - An **unverified sign-in** writes nothing: recording a signer-chosen string would let
        #   anyone squat `ceo@corp.example` against their own account.
        # - An address **another account holds** is never taken, whatever the sign-in proved.
        if asserted and (verified or provider is None):
            held_now = txn.get(ADDRESSES, (asserted,))
            if held_now is None or held_now.get("user_id") == user_id:
                if identity_row is None:
                    retire: tuple[str, ...] | None = ()
                elif "email" in identity_row:
                    retire = tuple(a for a in (identity_row.get("email"),) if a and a != asserted)
                else:
                    # A row from before identities recorded their address: the account's other
                    # primaries, which is what every rename retired then (ADR 0071).
                    retire = None
                AuthSessionStore._claim_address_in(txn, asserted, user_id, now, verified=verified, retire=retire)

        primary = AuthSessionStore._primary_address_in(txn, user_id) or (
            existing.get("email") if existing is not None else None
        )
        created_at = existing["created_at"] if existing is not None else now
        derived = dict(existing.get("group_roles") or {}) if existing is not None else {}
        if provider and group_roles_max_age is not None:
            if group_roles:
                derived[provider] = {
                    "roles": sorted(set(group_roles)),
                    "synced_at": now,
                    "expires_at": now + group_roles_max_age,
                }
            else:
                derived.pop(provider, None)
        row = {
            # The current primary address, denormalized for the directory listing and the share
            # lookup. `addresses` is authoritative; this follows it.
            "email": primary,
            "name": name,
            "picture": picture,
            "hd": hd,
            # Which provider signed them in *this time*; the full set lives in ``auth/identities``.
            "provider": provider,
            # Stamped once — the first non-None wins, measured against a real value rather than
            # a row's existence: a pre-created grant carries ``tenant_key: None`` (nobody had
            # signed in to derive one) and the adopting sign-in is its one chance to stamp it.
            # A brand-new account whose provider offers none is its own tenant, named by its
            # account id — never by its address, which is exactly the mutable thing a tenant must
            # not follow (ADR 0071).
            "tenant_key": (
                existing.get("tenant_key")
                if existing is not None and existing.get("tenant_key") is not None
                else (tenant_key if tenant_key is not None else (None if existing is not None else user_id))
            ),
            "created_at": created_at,
            "updated_at": now,
            # Access is project-local and managed separately from the IdP profile refresh.
            "roles": list(existing.get("roles", [])) if existing is not None else [],
            "disabled": bool(existing.get("disabled")) if existing is not None else False,
        }
        if derived:
            row["group_roles"] = derived
        # The application's key is bound once by `bind_application_account` and must survive every
        # sign-in: dropping it here would let the next bind adopt whatever key the sign-in derived,
        # which is exactly the change ADR 0235 refuses.
        if existing is not None and existing.get("application_account_id") is not None:
            row["application_account_id"] = existing["application_account_id"]
        txn.put(USERS, (user_id,), row)
        if provider and subject:
            if identity_row is None:
                AuthSessionStore._link_identity_in(
                    txn,
                    provider,
                    subject,
                    user_id,
                    issuer=issuer,
                    email=asserted if verified else None,
                    method=method,
                )
            else:
                refreshed = dict(identity_row)
                if issuer and not refreshed.get("issuer"):
                    refreshed["issuer"] = issuer
                if asserted and verified:
                    refreshed["email"] = asserted
                if refreshed != identity_row:
                    txn.put(IDENTITIES, (provider, subject), refreshed)
        return ResolvedAccount(user_id, row["tenant_key"])

    @staticmethod
    def _resolve_identity_in(view: ReadView, provider: str, subject: str) -> str | None:
        """The account this provider's opaque id already belongs to, or ``None`` on a first sight.

        One point read, and the authoritative one: once an identity is linked, the account it
        points at is settled, so a person whose address later changes at the issuer keeps landing
        on the row they have always had.
        """
        row = view.get(IDENTITIES, (provider, subject))
        return row["user_id"] if row is not None else None

    @staticmethod
    def _account_for_address_in(view: ReadView, address: str | None) -> str | None:
        """The account an address currently names, or ``None``.

        ``None`` for an address nobody holds *and* for one whose holder has moved on: a superseded
        row still exists — the address is not free, and it records where it pointed — but it no
        longer resolves. Reaching an account through an address its holder has left is how a
        recycled address turns into someone else's account.
        """
        if not address:
            return None
        row = view.get(ADDRESSES, (address,))
        if row is None or row.get("superseded_at") is not None:
            return None
        return row["user_id"]

    @staticmethod
    def _address_verified_in(view: ReadView, address: str | None) -> bool:
        """Whether ownership of ``address`` has ever been proven."""
        if not address:
            return False
        row = view.get(ADDRESSES, (address,))
        return row is not None and row.get("verified_at") is not None

    @staticmethod
    def _primary_address_in(view: ReadView, user_id: str) -> str | None:
        """The account's current primary address, for the denormalized ``email`` field."""
        for (address,), row in view.prefix(ADDRESSES):
            if row.get("user_id") == user_id and row.get("is_primary") and not row.get("superseded_at"):
                return address
        return None

    @staticmethod
    def _claim_address_in(
        txn: WriteView,
        address: str,
        user_id: str,
        now,
        *,
        verified: bool = True,
        retire: tuple[str, ...] | None = None,
    ) -> None:
        """Record that ``address`` names ``user_id``, and retire whatever it replaces.

        Idempotent for the common case — a returning signer asserting the address they already
        hold rewrites the same row. The interesting case is the rename: the new address is recorded
        and what it replaces is stamped ``superseded_at``, still pointing here, so it is neither free
        for a stranger nor a second account for this person.

        ``retire`` names what it replaces. ``None`` is the account's other primaries — every rename's
        answer while an account had one identity's address at a time, and still the answer for an
        identity row from before identities recorded theirs. A tuple is exactly those addresses: since
        ADR 0237 two identities of one account may assert two addresses, and one provider renaming its
        user must not supersede what another provider asserts. The recorded address is primary when it
        replaces the primary, or when the account has none.

        An address already held by *another* account is never taken. The caller has not asked for
        that; this is the second gate, because silently repointing an address is a takeover with no
        error message.
        """
        held = txn.get(ADDRESSES, (address,))
        if held is not None and held.get("user_id") != user_id:
            return
        # Only a verified assertion retires the address it replaces. An unverified one records an
        # address this account did not have; it never decides that an address it *did* have is
        # over, which is the decision the takeover turned on.
        primary = retire is None
        if verified:
            for (other,), row in list(txn.prefix(ADDRESSES)):
                if other == address or row.get("user_id") != user_id:
                    continue
                if (retire is None and row.get("is_primary")) or (retire is not None and other in retire):
                    primary = primary or bool(row.get("is_primary"))
                    row["is_primary"] = False
                    row["superseded_at"] = row.get("superseded_at") or now
                    txn.put(ADDRESSES, (other,), row)
        if not primary:
            primary = (held is not None and bool(held.get("is_primary"))) or (
                AuthSessionStore._primary_address_in(txn, user_id) is None
            )
        txn.put(
            ADDRESSES,
            (address,),
            {
                "user_id": user_id,
                "is_primary": primary,
                # Proven once is proven: a later lapse in the issuer's verification must not
                # un-prove an address, and only this path is reached by a verified assertion.
                "verified_at": (held or {}).get("verified_at") or (now if verified else None),
                "superseded_at": None,
            },
        )

    @staticmethod
    def _link_identity_in(
        txn: WriteView,
        provider: str,
        subject: str,
        user_id: str,
        *,
        issuer: str | None = None,
        email: str | None = None,
        method: str | None = None,
        linked_by: str | None = None,
    ) -> None:
        """Record that ``(provider, subject)`` proves ``user_id``. Written once; never moved.

        The optional fields are the record ADR 0237 keeps of *how*: the issuer the subject is pinned
        to, the address this identity asserted, the operation that linked it and who decided.
        """
        # `email` is written even when there is none: its *presence* is what tells a row written under
        # ADR 0237 from one written before it, which a rename treats differently (`_upsert_user_in`).
        row: dict[str, Any] = {"user_id": user_id, "linked_at": now_utc(), "email": email or None}
        for key, value in (("issuer", canonical_issuer(issuer)), ("method", method), ("linked_by", linked_by)):
            if value:
                row[key] = value
        txn.put(IDENTITIES, (provider, subject), row)

    @staticmethod
    def _create_pending_user_in(txn: WriteView, email: str, name: str, roles: list[str]) -> dict | None:
        """The pre-created account, or ``None`` when this address is already in the directory.

        A grant is an ordinary account row carrying ``pending: True``, plus the address row that
        names it. The address is written **unverified**: an operator asking for someone to have
        access is not that person proving they own the address, and until they do, the share
        lookup must not resolve it (`_get_user_by_email_in`) — otherwise typing an address here
        would widen a conversation to whoever eventually claims it.

        Claiming it needs no special case: the first provider-verified sign-in asserting this
        address resolves to this very account and clears the flag.
        """
        normalized = normalize_email(email)
        if not normalized or txn.get(ADDRESSES, (normalized,)) is not None:
            return None
        now = now_utc()
        user_id = new_account_id()
        row = {
            "email": normalized,
            "name": name,
            "picture": None,
            "hd": None,
            "provider": None,
            "tenant_key": None,
            "created_at": now,
            "updated_at": now,
            "roles": sorted(set(roles)),
            "disabled": False,
            "pending": True,
        }
        txn.put(USERS, (user_id,), row)
        AuthSessionStore._claim_address_in(txn, normalized, user_id, now, verified=False)
        return _directory_row(user_id, row, email_verified=False)

    @staticmethod
    def _update_user_access_in(
        txn: WriteView,
        user_id: str,
        roles: list[str],
        disabled: bool,
    ) -> dict | None:
        row = txn.get(USERS, (user_id,))
        if row is None:
            return None
        row["roles"] = sorted(set(roles))
        row["disabled"] = disabled
        row["updated_at"] = now_utc()
        txn.put(USERS, (user_id,), row)
        return _directory_row(
            user_id,
            row,
            email_verified=AuthSessionStore._address_verified_in(txn, row.get("email")),
        )

    @staticmethod
    def _delete_user_in(txn: WriteView, user_id: str) -> dict | None:
        """Every row that names ``user_id``, in one transaction.

        One transaction because a half-deleted account is a worse state than either end of this: an
        address freed while the account still holds it, or a session that outlives the account it
        belongs to and resolves to a row that is gone.

        The three sweeps are scans rather than index reads: none of these tables is keyed by
        account, and the alternative — a per-account index — is three more index tables to keep
        correct for a write an operator makes by hand. ``addresses`` and ``identities`` are bounded
        by the directory the way :data:`DIRECTORY_LIMIT` describes; ``sessions`` is bounded only by
        the sweep that collects expired rows, so this is the first place to want an index if a
        deployment ever finds the scan expensive.
        """
        account = txn.get(USERS, (user_id,))
        if account is None:
            return None
        # Collected before deleting, so nothing is removed out from under a scan of the same table.
        addresses = [key for key, row in txn.prefix(ADDRESSES) if row.get("user_id") == user_id]
        identities = [key for key, row in txn.prefix(IDENTITIES) if row.get("user_id") == user_id]
        sessions = [key for key, row in txn.prefix(SESSIONS) if row.get("user_id") == user_id]
        grants = [key for key, row in txn.prefix(LINK_GRANTS) if row.get("user_id") == user_id]
        for key in grants:
            txn.delete(LINK_GRANTS, key)
        for key in addresses:
            txn.delete(ADDRESSES, key)
        for key in identities:
            txn.delete(IDENTITIES, key)
        for (session_id,) in sessions:
            # Through the session's own deleter, so the by-expiry index cannot be left holding a row
            # for a session that no longer exists.
            AuthSessionStore._delete_session_in(txn, session_id)
        # Its service account keys and OAuth tokens (ADR 0266, ADR 0267): nothing it held may resolve.
        forget_accounts_in(txn, {user_id})
        txn.delete(CREDENTIALS, (user_id,))
        txn.delete(USERS, (user_id,))
        # `email_verified=False`: the addresses that could have proven it are gone with the account.
        return _directory_row(user_id, account, email_verified=False)

    @staticmethod
    def _identities_of_in(view: ReadView, user_id: str) -> list[dict]:
        # A scan, like `_delete_user_in`'s: `identities` is keyed by provider and subject, and an index
        # by account would be one more table to keep correct for an operator's occasional read.
        return [
            _identity_view(provider, subject, row)
            for (provider, subject), row in view.prefix(IDENTITIES)
            if row.get("user_id") == user_id
        ]

    @staticmethod
    def _link_identity_explicit_in(
        txn: WriteView,
        user_id: str,
        provider: str,
        subject: str,
        *,
        issuer: str | None,
        email: str | None,
        method: str,
        linked_by: str | None,
    ) -> dict:
        _check_linkable_identity(provider, subject)
        row = txn.get(USERS, (user_id,))
        if row is None:
            raise LinkTargetMissing("There is no such account.")
        if account_kind(row) == SERVICE_ACCOUNT_KIND:
            raise IdentityLinkRefused("A service account is nobody's sign-in; its locations are assigned to it.")
        existing = txn.get(IDENTITIES, (provider, subject))
        if existing is not None:
            if existing.get("user_id") != user_id:
                # Never moved: the account it proves is someone's, and moving it would hand that person's
                # way in to this account. An operator who means it unlinks it there first.
                raise IdentityLinkRefused(f"That {provider} identity already proves a different account.")
            pinned = canonical_issuer(existing.get("issuer"))
            if pinned and (issuer is not None or method == "self") and canonical_issuer(issuer) != pinned:
                raise IdentityLinkRefused("This identity belongs to a different issuer.")
            return _identity_view(provider, subject, existing)
        normalized = normalize_email(email) if email else None
        AuthSessionStore._link_identity_in(
            txn, provider, subject, user_id, issuer=issuer, email=normalized, method=method, linked_by=linked_by
        )
        return _identity_view(provider, subject, txn.get(IDENTITIES, (provider, subject)))

    @staticmethod
    def _unlink_identity_in(txn: WriteView, user_id: str, provider: str, subject: str) -> bool:
        row = txn.get(IDENTITIES, (provider, subject))
        if row is None or row.get("user_id") != user_id:
            return False
        txn.delete(IDENTITIES, (provider, subject))
        # The sessions this identity opened: same account, same provider, and the subject the session
        # snapshot recorded — or none recorded, which a sign-in path that never set one wrote, and which
        # is ended rather than guessed about.
        doomed = []
        for (session_id,), session in txn.prefix(SESSIONS):
            if session.get("user_id") != user_id or session.get("provider") != provider:
                continue
            recorded = (session.get("user_data") or {}).get("subject")
            if recorded in (None, subject):
                doomed.append(session_id)
        for session_id in doomed:
            AuthSessionStore._delete_session_in(txn, session_id)
        return True

    @staticmethod
    def _grant_link_in(
        txn: WriteView,
        user_id: str,
        provider: str,
        address: str,
        expires_in: timedelta,
        created_by: str | None,
    ) -> dict:
        _check_linkable_identity(provider, "-")
        normalized = normalize_email(address) if address else ""
        if not normalized or "@" not in normalized:
            raise IdentityLinkRefused("A link grant names the address the sign-in will assert.")
        if not timedelta(0) < expires_in <= MAX_LINK_GRANT_AGE:
            raise IdentityLinkRefused(f"A link grant expires within {MAX_LINK_GRANT_AGE.days} days.")
        row = txn.get(USERS, (user_id,))
        if row is None:
            raise LinkTargetMissing("There is no such account.")
        if account_kind(row) == SERVICE_ACCOUNT_KIND:
            raise IdentityLinkRefused("A service account is nobody's sign-in; its locations are assigned to it.")
        now = now_utc()
        grant = {"user_id": user_id, "created_at": now, "expires_at": now + expires_in}
        if created_by:
            grant["created_by"] = created_by
        txn.put(LINK_GRANTS, (provider, normalized), grant)
        return _grant_view(provider, normalized, grant)

    @staticmethod
    def _release_address_in(txn: WriteView, address: str) -> str | None:
        """Detach ``address`` from whatever account holds it, and answer which one that was.

        The administrator's answer to a genuinely recycled address, and deliberately a *release*
        rather than a transfer: an address never moves between accounts (ADR 0071). The row is
        deleted, so the address is free; the account keeps its history, its other addresses and
        every identity linked to it. Whoever the issuer gave the address to next signs in, matches
        nothing, and gets an account of their own — which is the correct outcome and the one the
        old "hand the key over, unlink the previous holder's identities" lever only approximated.
        """
        normalized = normalize_email(address) if address else ""
        row = txn.get(ADDRESSES, (normalized,)) if normalized else None
        if row is None:
            return None
        txn.delete(ADDRESSES, (normalized,))
        user_id = row["user_id"]
        account = txn.get(USERS, (user_id,))
        if account is not None and account.get("email") == normalized:
            account["email"] = AuthSessionStore._primary_address_in(txn, user_id)
            account["updated_at"] = now_utc()
            txn.put(USERS, (user_id,), account)
        return user_id

    @staticmethod
    def _get_user_by_email_in(view: ReadView, email: str) -> DirectoryUser | None:
        """Resolve a grantee by email (conversation sharing, ADR 0017).

        Two point reads: the address names the account, the account carries the profile. Only a
        *verified*, current address on a non-pending account resolves — a share may widen access to
        a proven address only, so a pending grant, a superseded address and an address nobody has
        proved are all ``None``, which is what leaves the caller parking a pending share instead.
        """
        normalized = normalize_email(email) if email else ""
        if not normalized:
            return None
        address = view.get(ADDRESSES, (normalized,))
        if address is None or address.get("superseded_at") is not None or address.get("verified_at") is None:
            return None
        user_id = address["user_id"]
        row = view.get(USERS, (user_id,))
        if row is None or row.get("pending"):
            return None
        return DirectoryUser(
            user_id=user_id,
            email=row.get("email"),
            name=row.get("name"),
            tenant_key=row.get("tenant_key"),
            email_verified=True,
        )

    @staticmethod
    def _get_users_by_ids_in(view: ReadView, user_ids: list[str]) -> dict[str, DirectoryUser]:
        out: dict[str, DirectoryUser] = {}
        for user_id in user_ids:
            row = view.get(USERS, (user_id,))
            if row is None:
                continue
            # Verification lives on the address row now, so it is read from there rather than
            # from a copy on the account that a profile refresh could contradict.
            primary = row.get("email")
            address = view.get(ADDRESSES, (primary,)) if primary else None
            out[user_id] = DirectoryUser(
                user_id=user_id,
                email=primary,
                name=row.get("name"),
                tenant_key=row.get("tenant_key"),
                email_verified=address is not None and address.get("verified_at") is not None,
            )
        return out

    @staticmethod
    def _get_credential_in(view: ReadView, user_id: str) -> Credential | None:
        row = view.get(CREDENTIALS, (user_id,))
        if row is None:
            return None
        return Credential(
            user_id=user_id,
            username=row["username"],
            password_hash=row["password_hash"],
            must_change_password=bool(row.get("must_change_password")),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _set_credential_in(
        txn: WriteView, user_id: str, username: str, password_hash: str, must_change_password: bool
    ) -> None:
        now = now_utc()
        existing = txn.get(CREDENTIALS, (user_id,))
        txn.put(
            CREDENTIALS,
            (user_id,),
            {
                "username": username,
                "password_hash": password_hash,
                "must_change_password": must_change_password,
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
            },
        )

    @staticmethod
    def _replace_credential_in(
        txn: WriteView, user_id: str, password_hash: str, must_change_password: bool | None
    ) -> bool:
        """``must_change_password=None`` means leave the flag exactly as stored — the rehash case,
        where nothing the user knows has changed."""
        row = txn.get(CREDENTIALS, (user_id,))
        if row is None:
            return False
        row["password_hash"] = password_hash
        if must_change_password is not None:
            row["must_change_password"] = must_change_password
        row["updated_at"] = now_utc()
        txn.put(CREDENTIALS, (user_id,), row)
        return True

    @staticmethod
    def _cleanup_expired_in(txn: WriteView) -> None:
        """The TTL sweep: a range walk of ``sessions_by_expiry`` up to now (deleting session and
        index row together), and — the states table being tiny and short-lived — a full scan of
        ``oauth_states``."""
        now = now_utc()
        # hi = pack_key(now_ms + 1) sorts after every (expires_at_ms <= now_ms, session_id) key
        # and before any later-expiring one; range's hi bound is exclusive.
        for key, _ in txn.range(SESSIONS_BY_EXPIRY, hi=pack_key(to_ms(now) + 1)):
            txn.delete(SESSIONS, (key[1],))
            txn.delete(SESSIONS_BY_EXPIRY, key)
        for key, row in txn.prefix(OAUTH_STATES):
            if row["expires_at"] <= now:
                txn.delete(OAUTH_STATES, key)
        # Unspent link grants past their expiry (ADR 0237): already refused at read, swept here.
        for key, row in list(txn.prefix(LINK_GRANTS)):
            if row["expires_at"] <= now:
                txn.delete(LINK_GRANTS, key)
        # Expired OAuth requests, codes and tokens (ADR 0267).
        sweep_expired_in(txn, now)


def _session_tenant(row: dict) -> str | None:
    """The tenant a stored session's principal carries — read the way the identity provider reads
    it at request time (``metadata.tenant_key``, else the user id)."""
    user_data = row.get("user_data") or {}
    metadata = user_data.get("metadata") or {}
    return metadata.get("tenant_key") or row.get("user_id")


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every account of one tenant, with every row that
    names it — :meth:`AuthSessionStore.delete_user` applied to the whole tenant in one sweep.

    None of these tables is keyed by tenant (identity precedes tenancy — see ``tables``), so the
    tenant's accounts are found by scanning ``users`` for the account tenant, read exactly as the
    account inventory reads it (``tenant_key``, else the account id), and every other table is
    scanned once for rows naming one of them. A session goes when its account goes *or* when its
    own snapshot carries the tenant, because the snapshot — not the row — is what a request's
    principal is built from.

    Kept on purpose:

    * a **pending** grant (``tenant_key: None``) belongs to no tenant until its first sign-in claims
      it, so no tenant's erase takes it;
    * ``oauth_states`` is a redirect in flight before any account or tenant is known — it names
      neither, and expires within minutes.
    """
    accounts = {
        user_id
        for (user_id,), row in view.prefix(USERS)
        if (row.get("tenant_key") or (None if row.get("pending") else user_id)) == tenant_id
    }
    # Collected before deleting, so nothing is removed out from under a scan of the same table.
    grants = [key for key, row in view.prefix(LINK_GRANTS) if row.get("user_id") in accounts]
    addresses = [key for key, row in view.prefix(ADDRESSES) if row.get("user_id") in accounts]
    identities = [key for key, row in view.prefix(IDENTITIES) if row.get("user_id") in accounts]
    sessions = [
        key for key, row in view.prefix(SESSIONS) if row.get("user_id") in accounts or _session_tenant(row) == tenant_id
    ]
    return {
        # The tenant's service account keys and OAuth tokens (ADR 0266, ADR 0267).
        **forget_accounts_in(view, accounts),
        LINK_GRANTS.name: sum(view.delete(LINK_GRANTS, key) for key in grants),
        ADDRESSES.name: sum(view.delete(ADDRESSES, key) for key in addresses),
        IDENTITIES.name: sum(view.delete(IDENTITIES, key) for key in identities),
        # Through the session's own deleter, so the by-expiry index goes with each session.
        SESSIONS.name: sum(AuthSessionStore._delete_session_in(view, session_id) for (session_id,) in sessions),
        CREDENTIALS.name: sum(view.delete(CREDENTIALS, (user_id,)) for user_id in accounts),
        USERS.name: sum(view.delete(USERS, (user_id,)) for user_id in accounts),
    }


def user_model_of(request: Request) -> type[User]:
    """The user model ``auth(user_model=...)`` declared for the app serving ``request``; :class:`User`
    before the extension starts."""
    state = auth_state(request)
    return state.user_model if state is not None else User


def session_store(request: Request) -> AuthSessionStore:
    """The store over the server's database that restores sessions as the app's own user model.

    The one way a request-path read should build the store: every ``AuthSessionStore(database(request))``
    that then calls ``get_session`` would hand back a plain ``User`` and silently drop the fields the
    app's factory put there.
    """
    return AuthSessionStore(database(request), user_model=user_model_of(request))
