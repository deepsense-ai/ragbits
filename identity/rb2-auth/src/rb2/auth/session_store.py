"""ragbits-db-backed ``SessionStore`` behind every sign-in provider.

Rewritten from the sync-psycopg version: same public async surface, but the rows now live in the
embedded redb file under the ``auth`` module namespace (see ``tables.py`` for every table and key
shape). SQL's implicit machinery becomes explicit here: the upsert's ``ON CONFLICT`` is a
get-before-put inside the write transaction, the ``lower(email)`` index is the ``users_by_email``
table this class alone maintains, consume-once state deletion is get+check+delete in ONE write
transaction, and the TTL sweep walks the ``sessions_by_expiry`` index instead of a ``WHERE
expires_at <= now()`` delete.

The caller hands in the process-wide :class:`rb2.db.Database`; there is no connection lifecycle
to own. Write bodies are factored as ``_x_in(txn, ...)`` helpers so they compose inside a single
``awrite`` transaction without ever nesting one.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import NamedTuple

from rb2.ext.identity import ACCOUNT_ORIGINS, ORIGIN_UNKNOWN

from .credentials import PASSWORD_PROVIDER, Credential
from .tables import (
    AUTH,
    CREDENTIALS,
    OAUTH_STATES,
    SESSIONS,
    SESSIONS_BY_EXPIRY,
    USERS,
    USERS_BY_EMAIL,
    now_utc,
    to_ms,
)
from .types import DirectoryUser, Session, SessionStore, User

_STATE_TTL_MINUTES = 10

#: Marks the ``user_id`` of a directory row an operator created before its owner ever signed in.
PENDING_PREFIX = "pending_"


class ConsumedState(NamedTuple):
    """What a one-time OAuth2 state was holding, and whether it was still valid.

    A named tuple rather than a bare one because it grew a third member: unpacking keeps working
    for callers that want ``valid, return_to, verifier``, and the fields are readable at the two
    call sites that only care about one of them.
    """

    valid: bool
    return_to: str | None
    #: The PKCE verifier minted with this state, or ``None`` for a flow that used no PKCE.
    code_verifier: str | None


def pending_user_id(email: str, provider: str) -> str:
    """The directory id a pre-created row for ``email`` on ``provider`` takes until it is claimed.

    *Derived from the address*, which is the whole point: an OAuth provider mints its own opaque id
    (Google's is ``google_<sub>``) that nobody can know in advance, so a pre-created row can only be
    found again by the one identifier the operator does know. Deriving it also means pre-creating
    the same address twice is the same key rather than a second row.

    **The provider is part of the key, and that is a security property.** Identities are
    provider-scoped: ``alice@corp`` via Google and ``alice@corp`` via some other issuer are two
    different users, and an operator's grant names one of them. Keyed on the address alone, a grant
    an operator wrote for one provider would be claimed by the first verified sign-in from *any*
    provider — handing one issuer's assertion the roles meant for another's, which is the merge-by-
    email hazard this design exists to avoid.

    A hash rather than the address itself, for two reasons. This id travels as a path segment on
    ``/admin/users/{user_id}`` — which the launcher restricts to ``[A-Za-z0-9_.-]`` before relaying
    — and an address contains ``@``, so the literal form would produce a row the console could list
    and never edit. It also keeps an address out of launcher URLs and access logs.

    The two parts are joined by a NUL, which neither an address nor a provider name can contain, so
    no pair of (address, provider) can collide with another by straddling the boundary.
    """
    material = f"{provider.strip().lower()}\0{email.strip().lower()}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"{PENDING_PREFIX}{digest[:32]}"


#: Ceiling on one unfiltered directory listing. Deliberately far above any directory an operator
#: would page through by eye — it is a backstop against an unbounded read, not a page size, and the
#: route says when it bites (#268).
DIRECTORY_LIMIT = 5_000


class AuthSessionStore(SessionStore):
    def __init__(self, db: Database) -> None:
        self.db = db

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
        self, state: str, return_to: str | None = None, code_verifier: str | None = None
    ) -> None:
        """Park what the callback will need, against the one-time state that identifies it.

        ``code_verifier`` is the PKCE secret (RFC 7636): the authorization request carries only its
        SHA-256 hash, and the token exchange presents this. It lives here, server-side, beside the
        state — never in the browser — which is what makes an intercepted authorization code
        unusable by anyone but the caller who started the flow.
        """
        expires_at = now_utc() + timedelta(minutes=_STATE_TTL_MINUTES)
        await self.db.awrite(
            lambda txn: txn.put(
                OAUTH_STATES,
                (state,),
                {"return_to": return_to, "expires_at": expires_at, "code_verifier": code_verifier},
            ),
            AUTH.module_id,
        )

    async def consume_oauth_state(self, state: str) -> ConsumedState:
        return await self.db.awrite(lambda txn: self._consume_oauth_state_in(txn, state), AUTH.module_id)

    async def upsert_user(
        self,
        *,
        user_id: str,
        email: str | None,
        name: str,
        picture: str | None = None,
        hd: str | None = None,
        provider: str | None = None,
        tenant_key: str | None = None,
        email_verified: bool | None = None,
    ) -> None:
        await self.db.awrite(
            lambda txn: self._upsert_user_in(
                txn, user_id, email, name, picture, hd, provider, tenant_key, email_verified
            ),
            AUTH.module_id,
        )

    async def create_pending_user(
        self,
        *,
        email: str,
        name: str,
        roles: list[str],
        provider: str,
    ) -> dict | None:
        """Pre-create a directory row for someone who has never signed in, or ``None`` if this
        address already has one on ``provider`` (or is already in the directory at all).

        This is how an operator grants access ahead of time. The row is a real ``auth/users`` row —
        so it lists, edits, replicates and erases exactly like any other — under a
        :func:`pending_user_id`, and it is *adopted* by :meth:`upsert_user` the first time that
        address authenticates **through this same provider**, which is where the roles set here
        become the roles the real row carries (ADR 0048).

        It is deliberately written ``email_verified=False``: nobody has proved they own this
        address yet. That is what keeps :meth:`get_user_by_email` from resolving it, so typing an
        address here can never widen a conversation share to whoever eventually claims it.
        """
        return await self.db.awrite(
            lambda txn: self._create_pending_user_in(txn, email, name, roles, provider), AUTH.module_id
        )

    async def get_user_by_email(self, email: str) -> DirectoryUser | None:
        """Resolve an invited collaborator by email (conversation sharing, ADR 0017).

        Email is neither unique nor case-normalised in ``auth/users`` (a user can re-register under
        a new provider, or change address), so this scans the lowercased address's ``users_by_email``
        entries and returns the most recently updated match — the row most likely to reflect who that
        address belongs to now. Only *verified* rows are considered: a share may widen access to a
        verified address only, so an unverified row is skipped, and the caller falls back to an
        email-bound invite link. Returns ``None`` for a blank address or one no verified signed-in
        user has."""
        return await self.db.aread(lambda view: self._get_user_by_email_in(view, email))

    async def get_users_by_ids(self, user_ids: list[str]) -> dict[str, DirectoryUser]:
        """Resolve several user ids to their directory identities at once (name/email for display),
        keyed by id. Used to render a conversation's grantee list without an N+1 lookup; ids with no
        row are simply absent from the result (the caller degrades to showing the raw id)."""
        return await self.db.aread(lambda view: self._get_users_by_ids_in(view, user_ids))

    async def get_user_access(self, user_id: str) -> tuple[list[str], bool]:
        row = await self.db.aread(lambda view: view.get(USERS, (user_id,)))
        if row is None:
            return ([], False)
        return (list(row.get("roles", [])), bool(row.get("disabled")))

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
                    {
                        "user_id": key[0],
                        **row,
                        "roles": row.get("roles", []),
                        "disabled": bool(row.get("disabled")),
                        "pending": bool(row.get("pending")),
                    }
                )
            return (rows, False)

        return await self.db.aread(read)

    async def update_user_access(self, user_id: str, *, roles: list[str], disabled: bool) -> dict | None:
        return await self.db.awrite(
            lambda txn: self._update_user_access_in(txn, user_id, roles, disabled), AUTH.module_id
        )

    # --- local password credentials ----------------------------------------------------------

    async def get_credential(self, user_id: str) -> Credential | None:
        """The local account's stored secret, or ``None`` if this id has no local credential.

        The only read of ``auth/credentials`` in the package. Every other read path — ``list_users``,
        ``get_user_access``, the directory lookups — goes to ``auth/users`` and therefore cannot
        carry a hash even by mistake, which is the whole reason the two are separate tables.
        """
        return await self.db.aread(lambda view: self._get_credential_in(view, user_id))

    async def set_password(
        self, user_id: str, *, username: str, password_hash: str, must_change_password: bool
    ) -> None:
        """Create-or-replace a local account: the profile row **and** its credential, atomically.

        One ``awrite`` over two ``_in`` bodies rather than two calls, because the halves are not
        independently useful: a credential with no profile row is a login that resolves to a user
        the directory has never heard of, and a profile row with no credential is an account nobody
        can sign in to that nonetheless occupies its username. Composing the bodies inside the one
        transaction is also the only shape allowed here — each of these opens its own ``begin_write``
        if called on its own, and nesting those deadlocks (ADR 0014).

        The profile half goes through the same ``_upsert_user_in`` an OAuth2 sign-in uses, so a
        re-set preserves ``created_at`` and the project-local ``roles``/``disabled`` exactly as a
        profile refresh does — an administrator resetting a password does not silently restore
        access they had revoked.
        """

        def write(txn: WriteView) -> None:
            self._upsert_user_in(
                txn,
                user_id,
                None,  # email: a local account has none until the console can set one
                username,
                None,  # picture
                None,  # hd — the Google Workspace claim; meaningless here
                PASSWORD_PROVIDER,
                # No hosted domain to derive tenancy from, so a local user is their own tenant —
                # the same answer `derive_tenant_key` falls back to for a personal Google account,
                # and the isolating one.
                user_id,
                False,  # email_verified: nothing verified an address that was never collected
            )
            self._set_credential_in(txn, user_id, username, password_hash, must_change_password)

        await self.db.awrite(write, AUTH.module_id)

    async def create_local_user(
        self, user_id: str, *, username: str, password_hash: str, roles: list[str], must_change_password: bool
    ) -> dict | None:
        """Create a local account *and* its roles in one transaction, or ``None`` if the id is taken.

        The create-shaped sibling of :meth:`set_password`, which is deliberately create-or-replace so
        an administrator can reset a forgotten password. "Add a user" must not silently reset an
        existing one, so this refuses instead — and it is the difference between a 201 and a 409 on
        the console's form.

        Roles are written in the same transaction rather than by a following ``update_user_access``:
        a local account that exists but has not got the roles the operator asked for is a wrong
        answer, and a second call is a second chance to fail between them.
        """

        def write(txn: WriteView) -> dict | None:
            if txn.get(USERS, (user_id,)) is not None:
                return None
            self._upsert_user_in(
                txn,
                user_id,
                None,  # email: a local account has none until the console can set one
                username,
                None,  # picture
                None,  # hd — the Google Workspace claim; meaningless here
                PASSWORD_PROVIDER,
                # A local user is their own tenant, exactly as `set_password` decides it.
                user_id,
                False,  # email_verified: nothing verified an address that was never collected
            )
            self._set_credential_in(txn, user_id, username, password_hash, must_change_password)
            return self._update_user_access_in(txn, user_id, roles, disabled=False)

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

    @staticmethod
    def _get_session_in(view: ReadView, session_id: str) -> Session | None:
        row = view.get(SESSIONS, (session_id,))
        if row is None or row["expires_at"] <= now_utc():
            return None
        return Session(
            session_id=session_id,
            user=User.model_validate(row["user_data"]),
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
            return ConsumedState(False, None, None)
        txn.delete(OAUTH_STATES, (state,))
        if row["expires_at"] <= now_utc():
            return ConsumedState(False, None, None)
        return ConsumedState(True, row.get("return_to"), row.get("code_verifier"))

    @staticmethod
    def _upsert_user_in(
        txn: WriteView,
        user_id: str,
        email: str | None,
        name: str,
        picture: str | None,
        hd: str | None,
        provider: str | None,
        tenant_key: str | None,
        email_verified: bool | None,
    ) -> None:
        """The ON CONFLICT upsert, plus THE single maintainer of ``users_by_email``: the stale
        index entry is deleted when the user's email changes, and a fresh one written for the
        current address."""
        now = now_utc()
        existing = txn.get(USERS, (user_id,))
        created_at = existing["created_at"] if existing is not None else now
        # A first sign-in adopts whatever an operator pre-granted to this address, in the same
        # transaction that creates the real row: the provider's opaque id is only knowable now, so
        # this is the one moment the pending row and its owner can be connected. For a row that
        # already exists there is nothing to adopt — its own access is authoritative.
        #
        # Only a *verified* address may claim a grant, and only a grant written for the same
        # provider. The operator named an address, not a person, so the provider's assertion that
        # this signer owns it is the whole basis of the match; an unverified sign-in leaves the
        # pending row in place, where it still reads as unclaimed. And that assertion is only worth
        # what the issuer behind it is worth, so it claims that issuer's grant and no other.
        adopted = (
            AuthSessionStore._adopt_pending_in(txn, email, provider) if existing is None and email_verified else None
        )
        if adopted is not None:
            created_at = adopted.get("created_at", created_at)
        access_from = existing if existing is not None else adopted
        txn.put(
            USERS,
            (user_id,),
            {
                "email": email,
                "name": name,
                "picture": picture,
                "hd": hd,
                "provider": provider,
                "tenant_key": tenant_key,
                "email_verified": email_verified,
                "created_at": created_at,
                "updated_at": now,
                # Access is project-local and managed separately from the IdP profile refresh.
                "roles": access_from.get("roles", []) if access_from is not None else [],
                "disabled": bool(access_from.get("disabled")) if access_from is not None else False,
            },
        )
        old_email = existing.get("email") if existing is not None else None
        old_lower = old_email.strip().lower() if old_email else None
        new_lower = email.strip().lower() if email else None
        if old_lower is not None and old_lower != new_lower:
            txn.delete(USERS_BY_EMAIL, (old_lower, user_id))
        if new_lower is not None:
            txn.put(USERS_BY_EMAIL, (new_lower, user_id), {"updated_at": now, "email_verified": email_verified})

    @staticmethod
    def _adopt_pending_in(txn: WriteView, email: str | None, provider: str | None) -> dict | None:
        """Claim and remove the pending row for ``email`` **on ``provider``**, or ``None`` if there
        is none.

        A keyed lookup, not an index scan: :func:`pending_user_id` derives the id from the address
        and the provider, which is precisely why pre-creation keys rows that way. Matching on both
        is what keeps a grant an operator wrote for one issuer from being claimed by a sign-in from
        another — see :func:`pending_user_id`.

        A sign-in with no provider recorded adopts nothing. There is no address-only grant to claim
        any more, and guessing which one was meant is exactly the merge this avoids.
        """
        if not email or not provider:
            return None
        key = pending_user_id(email, provider)
        row = txn.get(USERS, (key,))
        if row is None or not row.get("pending"):
            return None
        txn.delete(USERS, (key,))
        return row

    @staticmethod
    def _create_pending_user_in(txn: WriteView, email: str, name: str, roles: list[str], provider: str) -> dict | None:
        normalized = email.strip().lower()
        if not normalized or AuthSessionStore._email_taken_in(txn, normalized, provider):
            return None
        now = now_utc()
        user_id = pending_user_id(normalized, provider)
        row = {
            "email": email.strip(),
            "name": name,
            "picture": None,
            "hd": None,
            "provider": provider,
            "tenant_key": None,
            # Nobody has proved they own this address yet — see create_pending_user.
            "email_verified": False,
            "created_at": now,
            "updated_at": now,
            "roles": sorted(set(roles)),
            "disabled": False,
            "pending": True,
        }
        txn.put(USERS, (user_id,), row)
        # No ``users_by_email`` entry on purpose. That index answers "which signed-in user owns this
        # address" and every read of it requires a verified row, so a pending entry could only ever
        # be skipped; leaving it out keeps upsert_user the index's single maintainer (tables.py).
        return {"user_id": user_id, **row}

    @staticmethod
    def _email_taken_in(view: ReadView, email_lower: str, provider: str) -> bool:
        """Whether the directory already knows this address — as a signed-in user (verified or not)
        or as a row someone already pre-created. Both make a second pre-creation a conflict.

        The pending half is scoped to ``provider``: identities are provider-scoped, so a grant for
        this address on *another* issuer is a different user and not a conflict with this one. The
        signed-in half deliberately is not — a person already in the directory under this address
        should be edited where they are, not shadowed by a grant that would give the operator two
        rows for one person.
        """
        if view.get(USERS, (pending_user_id(email_lower, provider),)) is not None:
            return True
        for _key, _entry in view.prefix(USERS_BY_EMAIL, email_lower):
            return True
        return False

    @staticmethod
    def _update_user_access_in(txn: WriteView, user_id: str, roles: list[str], disabled: bool) -> dict | None:
        row = txn.get(USERS, (user_id,))
        if row is None:
            return None
        row["roles"] = sorted(set(roles))
        row["disabled"] = disabled
        row["updated_at"] = now_utc()
        txn.put(USERS, (user_id,), row)
        return {"user_id": user_id, **row}

    @staticmethod
    def _get_user_by_email_in(view: ReadView, email: str) -> DirectoryUser | None:
        normalized = email.strip().lower() if email else ""
        if not normalized:
            return None
        best: tuple[datetime, str] | None = None
        for key, entry in view.prefix(USERS_BY_EMAIL, normalized):
            # `email_verified` guards the match: a share may widen access to a verified address
            # only, so an unverified row is not a resolvable invitee.
            if not entry.get("email_verified"):
                continue
            if best is None or entry["updated_at"] > best[0]:
                best = (entry["updated_at"], key[1])
        if best is None:
            return None
        row = view.get(USERS, (best[1],))
        if row is None:
            return None
        return DirectoryUser(
            user_id=best[1],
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
            out[user_id] = DirectoryUser(
                user_id=user_id,
                email=row.get("email"),
                name=row.get("name"),
                tenant_key=row.get("tenant_key"),
                email_verified=bool(row.get("email_verified")),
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
