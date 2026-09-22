"""redb store for connection grants and their step-up CSRF states.

Generalized from the Google-only version: a grant's key is ``scope_key`` (a user id or a tenant key,
depending on the resolver — see ``base.CredentialResolver.scope_key_for``), and its payload is one
opaque ``credential_data`` blob whose shape only the resolver that wrote it understands. The store
itself never interprets that shape: it takes the app's one embedded :class:`rb2.db.Database`, and
every public coroutine runs its body inside one transaction on a worker thread
(``Database.awrite``/``aread``).

``credential_data`` is encrypted at rest with ``RAGBITS_CONNECTION_ENCRYPTION_KEY`` (a Fernet key) when
one is configured — resolvers and callers never see this, they always deal in plain ``dict``s; only
``_encode``/``_decode`` below know the stored string is ``"plain:" + json`` or ``"enc:" + <token>``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from rb2.web import CONNECTIONS_FEATURE_KEY
from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView

from .base import ConnectionGrant
from .config import connection_encryption_key

logger = logging.getLogger(__name__)

#: The extension id — durable, spelled once (ADR 0020): the web channel names it (the
#: ``features`` key the shipped frontend reads the catalog from), and the entry point,
#: ``Extension.id`` and the storage module handle all read it from here.
EXTENSION_ID = CONNECTIONS_FEATURE_KEY
CONNECTIONS_MODULE = ModuleHandle(EXTENSION_ID)

# -> {credential_data, tenant_id, expires_at, created_at, updated_at}
# Deliberately NOT keyed by session id: a connection's grant must outlive any single browser
# session — scope_key is the durable identity. `credential_data` is the opaque encoded string
# (see `_encode`); `expires_at` is nullable — None means "never expires / not applicable," a
# value in the past means "refresh before use," not "row is garbage" (grants are never
# TTL-swept; only the CSRF states below are).
# Replicates (ADR 0031) — a grant must survive a cohort move; encryption at rest of the
# replicated copy is #256. `tenant_id` is not part of the key (the key is the resolver's, opaque to
# this store) but is recorded in the value so a tenant erase can reach the row on the aggregate,
# which resolves a row's scope from its own `tenant`/`tenant_id` field; it is None for a grant
# written by a caller that has no tenant.
GRANTS = CONNECTIONS_MODULE.table("grants", key=("scope_key", "connection_id"))
# -> {scope_key, connection_id, connection_ids, tenant_id, return_to, expires_at}
# Short-lived CSRF state for a connection's step-up authorize/callback round trip. The flow is
# initiated by an *already-authenticated* caller, so the state binds scope_key, the connection(s)
# and the caller's tenant at mint time; the callback then trusts the state row for who and what —
# never a client-supplied query param. `connection_ids` is the whole list a merged consent was
# minted for (`BundleConnectable`); `connection_id` stays its first entry so a row reads the same
# way whichever flow wrote it. The tenant is on the row for the same reason as the rest: the
# callback route has no principal, and the grant it writes has to name its scope (ADR 0033).
# Consumed exactly once (`consume_oauth_state` deletes on read), otherwise expired after
# `_STATE_TTL_MINUTES` and swept by `cleanup_expired`. A single-use nonce,
# consumed by the instance that minted it — so it never replicates.
OAUTH_STATES = CONNECTIONS_MODULE.table("oauth_states", key=("state",), replicate=False)


def _upgrade(view: WriteView, from_version: int) -> None:
    """v1 → v2: drop every grant, because v1's keys cannot be translated into v2's.

    v1 keyed a user-scoped grant on the bare ``user_id``; v2 keys it on ``(tenant, user_id)``
    (:meth:`OAuth2Resolver.scope_key_for`) because a bare ``user_id`` is host-supplied on the embed
    path and therefore collides across tenants. Re-keying an existing row would require knowing
    which tenant it belonged to — and the row records only the ``scope_key``, so that information
    does not exist. It is not a hard migration, it is an undefined one, and the rows it would have
    to guess at are precisely the ambiguous ones the change exists to eliminate.

    Deleting rather than orphaning: left in place they are unreachable under the v2 key *and* they
    still hold live credential material that nothing can read, refresh or revoke. A token nobody can
    reach is not harmless, it is untracked. Every user reconnects once, which works cleanly because
    ``begin_authorize`` forces fresh consent whenever a grant cannot be resolved.
    """
    dropped = 0
    for key, _ in view.prefix(GRANTS):
        view.delete(GRANTS, key)
        dropped += 1
    logger.warning(
        "connections schema v%d → v2: deleted %d connection grant(s). v1 keyed a per-user grant on "
        "the bare user_id, which is host-supplied for embed tokens and so collides across tenants; "
        "v2 keys it on (tenant, user_id) and the old rows cannot be attributed to a tenant. Every "
        "user must reconnect once — the Connect button forces fresh consent.",
        from_version,
        dropped,
    )


SCHEMA = Schema(version=2, tables=[GRANTS, OAUTH_STATES], upgrade=_upgrade)

_STATE_TTL_MINUTES = 10  # matches AuthSessionStore's login-state TTL

_PLAIN_PREFIX = "plain:"
_ENC_PREFIX = "enc:"
_warned_plaintext = False  # module-level: the "storing plaintext" warning fires once per process


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _encode(credential_data: dict[str, Any]) -> str:
    """``dict`` -> the stored string, encrypted if a key is configured."""
    global _warned_plaintext
    plain = json.dumps(credential_data)
    key = connection_encryption_key()
    if key is None:
        if not _warned_plaintext:
            logger.warning(
                "RAGBITS_CONNECTION_ENCRYPTION_KEY is not set — connection credentials (OAuth "
                "tokens, API keys) are stored in plaintext. Do not run like this in production."
            )
            _warned_plaintext = True
        return _PLAIN_PREFIX + plain
    return _ENC_PREFIX + Fernet(key).encrypt(plain.encode("utf-8")).decode("ascii")


def _decode(value: str) -> dict[str, Any]:
    """The stored string -> ``dict``, decrypting first if it was encrypted."""
    if value.startswith(_PLAIN_PREFIX):
        return json.loads(value[len(_PLAIN_PREFIX) :])
    if value.startswith(_ENC_PREFIX):
        key = connection_encryption_key()
        if key is None:
            raise RuntimeError(
                "Stored connection credential is encrypted, but RAGBITS_CONNECTION_ENCRYPTION_KEY "
                "is not set — was the key removed/rotated without re-encrypting existing grants?"
            )
        try:
            plain = Fernet(key).decrypt(value[len(_ENC_PREFIX) :].encode("ascii"))
        except InvalidToken as exc:
            raise RuntimeError(
                "Stored connection credential could not be decrypted with the configured "
                "RAGBITS_CONNECTION_ENCRYPTION_KEY — wrong or rotated key?"
            ) from exc
        return json.loads(plain)
    raise ValueError(f"unrecognized credential_data encoding (expected {_PLAIN_PREFIX!r} or {_ENC_PREFIX!r} prefix)")


@dataclass(frozen=True)
class PendingAuthorization:
    """What one single-use OAuth2 ``state`` row was minted for — the callback's only source of
    truth about who the round trip belongs to (it has no principal of its own)."""

    scope_key: str
    connection_id: str
    tenant_id: str | None
    return_to: str | None
    #: Every connection the round trip was minted for — ``(connection_id,)`` for an ordinary
    #: Connect, the whole group for a merged consent. Always non-empty and always led by
    #: ``connection_id``, so a caller that only knows the singular field is never lied to.
    connection_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.connection_ids:
            object.__setattr__(self, "connection_ids", (self.connection_id,))


class ConnectionGrantStore:
    """The grant table's async surface, bound to the tenant whose grants it is about to touch.

    ``tenant_id`` is the scope every write names (ADR 0033): the key is the resolver's opaque
    ``scope_key``, so neither the change journal nor the aggregate can read a tenant off a grant
    row — the writer has to say it. It is recorded twice, and both copies are needed: on the
    envelope, so a tenant erase drops the grant's queued rows and its tombstone is filed under the
    right tenant; and in the row value, because the aggregate's erase matches a row by the row's
    own ``tenant``/``tenant_id`` field, not by the envelope's.

    ``None`` is the declared exception (#220 C12), not an oversight: a caller that genuinely has
    no tenant. Every route and the turn path have one — ``Principal.tenant_key`` is a ``str``, and
    an embed token falls back to its ``user_id`` for it — so the tenant-less store is what reads
    the state row in the callback (before the row says which tenant it is) and what sweeps expired
    CSRF states, neither of which writes a grant. A grant written through one stays outside every
    tenant erase; that is the ruled behaviour, not a hole to close by guessing.

    (C12 words the exception as "a ``scope_key`` that is a bare user id, for the embed case". That
    was schema v1. ``_upgrade`` deleted those rows precisely because a bare user id collides across
    tenants on the embed path, and :meth:`OAuth2Resolver.scope_key_for` has been tenant-qualified
    ever since.)
    """

    def __init__(self, db: Database, *, tenant_id: str | None = None) -> None:
        self.db = db
        self.tenant_id = tenant_id

    # --- grant CRUD -------------------------------------------------------------------------

    async def get_grant(self, scope_key: str, connection_id: str) -> ConnectionGrant | None:
        return await self.db.aread(lambda view: self._get_grant_in(view, scope_key, connection_id))

    async def list_grants(self, scope_key: str) -> list[ConnectionGrant]:
        """Every grant held for one scope.

        Raises on an empty ``scope_key`` rather than answering: this is a **prefix** scan, so an
        empty key matches every grant in the table — every user's, across every connection. Answering
        "here they all are" to a caller that failed to identify anyone is the one outcome this must
        never have, and returning ``[]`` would hide the caller's bug instead of naming it.

        (An empty scope reaches the request path only via an embed token minted with ``user_id=""`` —
        refused there by ``router._scope_key``; this is the same rule for ragbits's own callers.)
        """
        if not scope_key:
            raise ValueError("list_grants needs a real scope_key: an empty one prefix-matches every grant in the table")
        return await self.db.aread(lambda view: self._list_grants_in(view, scope_key))

    async def upsert_grant(
        self,
        *,
        scope_key: str,
        connection_id: str,
        credential_data: dict[str, Any],
        expires_at: datetime | None,
    ) -> None:
        await self.db.awrite(
            lambda txn: self._upsert_grant_in(txn, scope_key, connection_id, credential_data, expires_at),
            GRANTS.module_id,
            replicate=Context(self.tenant_id),
        )

    async def delete_grant(self, scope_key: str, connection_id: str) -> bool:
        return await self.db.awrite(
            lambda txn: txn.delete(GRANTS, (scope_key, connection_id)),
            GRANTS.module_id,
            replicate=Context(self.tenant_id),
        )

    # --- OAuth2 pending states — stored in the database so they survive a restart -------------

    async def save_oauth_state(
        self,
        state: str,
        *,
        scope_key: str,
        connection_id: str,
        return_to: str | None,
        connection_ids: Sequence[str] | None = None,
    ) -> None:
        """Mint the single-use CSRF state, carrying this store's tenant to the callback.

        ``connection_ids`` names every connection a merged consent covers; it must be led by
        ``connection_id``, so the row's two fields can never disagree about what the round trip is for.
        """
        ids = list(connection_ids) if connection_ids else [connection_id]
        if ids[0] != connection_id:
            raise ValueError("connection_ids must start with connection_id")
        await self.db.awrite(
            lambda txn: txn.put(
                OAUTH_STATES,
                (state,),
                {
                    "scope_key": scope_key,
                    "connection_id": connection_id,
                    "connection_ids": ids,
                    "tenant_id": self.tenant_id,
                    "return_to": return_to,
                    "expires_at": _now() + timedelta(minutes=_STATE_TTL_MINUTES),
                },
            ),
            OAUTH_STATES.module_id,
        )

    async def consume_oauth_state(self, state: str) -> PendingAuthorization | None:
        """What a valid, unconsumed ``state`` was minted for, else ``None``. Delete-on-read: a
        state is single-use, exactly like the login flow's — the get and the delete share one write
        transaction (the old ``DELETE .. RETURNING``)."""
        return await self.db.awrite(lambda txn: self._consume_oauth_state_in(txn, state), OAUTH_STATES.module_id)

    async def cleanup_expired(self) -> None:
        """Sweep expired CSRF states. Grants are intentionally never swept — ``expires_at`` means
        "refresh before use," not "row is garbage"."""
        await self.db.awrite(self._cleanup_expired_in, OAUTH_STATES.module_id)

    # --- transaction bodies (run on a worker thread inside one transaction) --------------------

    def _get_grant_in(self, view: ReadView, scope_key: str, connection_id: str) -> ConnectionGrant | None:
        row = view.get(GRANTS, (scope_key, connection_id))
        return None if row is None else self._row_to_grant(scope_key, connection_id, row)

    def _list_grants_in(self, view: ReadView, scope_key: str) -> list[ConnectionGrant]:
        return [
            self._row_to_grant(key[0], key[1], row)  # type: ignore[arg-type]
            for key, row in view.prefix(GRANTS, scope_key)
        ]

    def _upsert_grant_in(
        self,
        txn: WriteView,
        scope_key: str,
        connection_id: str,
        credential_data: dict[str, Any],
        expires_at: datetime | None,
    ) -> None:
        now = _now()
        existing = txn.get(GRANTS, (scope_key, connection_id))
        # The tenant this grant belongs to, so an erase of that tenant reaches the row on the
        # aggregate too (which matches a row by the row's own field, never by the envelope's). A
        # store with no tenant keeps what is already recorded rather than blanking it: a refresh
        # from a tenant-less path must not quietly take a grant back out of every tenant erase.
        #
        # Rows written before this field do not have it, and this store cannot fill them in:
        # `scope_key` is the resolver's, and reading a tenant out of it means knowing its format,
        # which only the resolver does (`Connectable` is a Protocol — an app can bring its own).
        # Not that the tenant is unrecoverable — the in-tree `OAuth2Resolver` length-prefixes it
        # exactly so the split is unambiguous — but that recovering it is the resolver's job, not
        # the storage layer's. A backfill therefore belongs where the catalog is (the extension
        # lifespan), asking each connection's resolver. Until one exists such a row stays outside
        # a tenant erase, and the next write from a caller that knows a tenant repairs it.
        tenant_id = self.tenant_id if self.tenant_id is not None else (existing or {}).get("tenant_id")
        txn.put(
            GRANTS,
            (scope_key, connection_id),
            {
                "credential_data": _encode(credential_data),
                "expires_at": expires_at,
                "tenant_id": tenant_id,
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
            },
        )

    @staticmethod
    def _consume_oauth_state_in(txn: WriteView, state: str) -> PendingAuthorization | None:
        row = txn.get(OAUTH_STATES, (state,))
        if row is None:
            return None
        txn.delete(OAUTH_STATES, (state,))
        if row["expires_at"] <= _now():
            return None  # expired: consumed (deleted) but not honored
        return PendingAuthorization(
            scope_key=row["scope_key"],
            connection_id=row["connection_id"],
            # Absent on a state row minted before the field existed (its TTL is 10 minutes, so
            # only across an upgrade): the callback then writes a tenant-less grant, exactly as
            # it did before.
            tenant_id=row.get("tenant_id"),
            return_to=row.get("return_to"),
            # Absent on a row minted before merged consents existed: one connection, the singular.
            connection_ids=tuple(row.get("connection_ids") or (row["connection_id"],)),
        )

    @staticmethod
    def _cleanup_expired_in(txn: WriteView) -> None:
        now = _now()
        for key, row in txn.prefix(OAUTH_STATES):
            if row["expires_at"] <= now:
                txn.delete(OAUTH_STATES, key)

    @staticmethod
    def _row_to_grant(scope_key: str, connection_id: str, row: dict) -> ConnectionGrant:
        return ConnectionGrant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data=_decode(row["credential_data"]),
            expires_at=row.get("expires_at"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
