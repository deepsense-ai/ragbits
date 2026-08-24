"""ragbits-db-backed ``SessionStore`` for the Google OAuth2/SSO backend.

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

from datetime import datetime, timedelta

from rb2.ext.identity import ACCOUNT_ORIGINS, ORIGIN_UNKNOWN

from .tables import AUTH, OAUTH_STATES, SESSIONS, SESSIONS_BY_EXPIRY, USERS, USERS_BY_EMAIL, now_utc, to_ms
from .types import DirectoryUser, Session, SessionStore, User

_STATE_TTL_MINUTES = 10

#: Ceiling on one unfiltered directory listing. Deliberately far above any directory an operator
#: would page through by eye — it is a backstop against an unbounded read, not a page size, and the
#: route says when it bites (@nb/task/0102).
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

    async def save_oauth_state(self, state: str, return_to: str | None = None) -> None:
        expires_at = now_utc() + timedelta(minutes=_STATE_TTL_MINUTES)
        await self.db.awrite(
            lambda txn: txn.put(OAUTH_STATES, (state,), {"return_to": return_to, "expires_at": expires_at}),
            AUTH.module_id,
        )

    async def consume_oauth_state(self, state: str) -> tuple[bool, str | None]:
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

    async def get_user_by_email(self, email: str) -> DirectoryUser | None:
        """Resolve an invited collaborator by email (conversation sharing, @nb/task/0013).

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
        they are not in the project. See @nb/task/0102 for real pagination.
        """

        def read(view: ReadView) -> tuple[list[dict], bool]:
            rows: list[dict] = []
            for key, row in view.prefix(USERS):
                if len(rows) >= limit:
                    return (rows, True)
                rows.append(
                    {"user_id": key[0], **row, "roles": row.get("roles", []), "disabled": bool(row.get("disabled"))}
                )
            return (rows, False)

        return await self.db.aread(read)

    async def update_user_access(self, user_id: str, *, roles: list[str], disabled: bool) -> dict | None:
        return await self.db.awrite(
            lambda txn: self._update_user_access_in(txn, user_id, roles, disabled), AUTH.module_id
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
    def _consume_oauth_state_in(txn: WriteView, state: str) -> tuple[bool, str | None]:
        """Consume-once: get + expiry check + delete in the one write transaction, so two
        concurrent callbacks presenting the same state cannot both succeed."""
        row = txn.get(OAUTH_STATES, (state,))
        if row is None:
            return (False, None)
        txn.delete(OAUTH_STATES, (state,))
        if row["expires_at"] <= now_utc():
            return (False, None)
        return (True, row.get("return_to"))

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
                "roles": existing.get("roles", []) if existing is not None else [],
                "disabled": bool(existing.get("disabled")) if existing is not None else False,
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
