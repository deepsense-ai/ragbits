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
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from rb2.db import Database, ModuleHandle, ReadView, Schema, TableSpec, WriteView

from .base import ConnectionGrant
from .config import connection_encryption_key

logger = logging.getLogger(__name__)

CONNECTIONS_MODULE = ModuleHandle("connections")

# (scope_key, connection_id) -> {credential_data, expires_at, created_at, updated_at}
# Deliberately NOT keyed by session id: a connection's grant must outlive any single browser
# session — scope_key is the durable identity. `credential_data` is the opaque encoded string
# (see `_encode`); `expires_at` is nullable — None means "never expires / not applicable," a
# value in the past means "refresh before use," not "row is garbage" (grants are never
# TTL-swept; only the CSRF states below are).
GRANTS = CONNECTIONS_MODULE.table("grants")
# (state,) -> {scope_key, connection_id, return_to, expires_at}
# Short-lived CSRF state for a connection's step-up authorize/callback round trip. The flow is
# initiated by an *already-authenticated* caller, so the state binds scope_key (and
# connection_id) at mint time; the callback then trusts the state row for who and what — never a
# client-supplied query param. Consumed exactly once (`consume_oauth_state` deletes on read),
# otherwise expired after `_STATE_TTL_MINUTES` and swept by `cleanup_expired`.
OAUTH_STATES = CONNECTIONS_MODULE.table("oauth_states")

SCHEMA = Schema(version=1, tables=[TableSpec(t.name) for t in (GRANTS, OAUTH_STATES)])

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


class ConnectionGrantStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # --- grant CRUD -------------------------------------------------------------------------

    async def get_grant(self, scope_key: str, connection_id: str) -> ConnectionGrant | None:
        return await self.db.aread(lambda view: self._get_grant_in(view, scope_key, connection_id))

    async def list_grants(self, scope_key: str) -> list[ConnectionGrant]:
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
        )

    async def delete_grant(self, scope_key: str, connection_id: str) -> bool:
        return await self.db.awrite(lambda txn: txn.delete(GRANTS, (scope_key, connection_id)), GRANTS.module_id)

    # --- OAuth2 pending states — stored in the database so they survive a restart -------------

    async def save_oauth_state(self, state: str, *, scope_key: str, connection_id: str, return_to: str | None) -> None:
        await self.db.awrite(
            lambda txn: txn.put(
                OAUTH_STATES,
                (state,),
                {
                    "scope_key": scope_key,
                    "connection_id": connection_id,
                    "return_to": return_to,
                    "expires_at": _now() + timedelta(minutes=_STATE_TTL_MINUTES),
                },
            ),
            OAUTH_STATES.module_id,
        )

    async def consume_oauth_state(self, state: str) -> tuple[str, str, str | None] | None:
        """Return ``(scope_key, connection_id, return_to)`` for a valid, unconsumed state, else
        ``None``. Delete-on-read: a state is single-use, exactly like the login flow's — the get
        and the delete share one write transaction (the old ``DELETE .. RETURNING``)."""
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

    @staticmethod
    def _upsert_grant_in(
        txn: WriteView,
        scope_key: str,
        connection_id: str,
        credential_data: dict[str, Any],
        expires_at: datetime | None,
    ) -> None:
        now = _now()
        existing = txn.get(GRANTS, (scope_key, connection_id))
        txn.put(
            GRANTS,
            (scope_key, connection_id),
            {
                "credential_data": _encode(credential_data),
                "expires_at": expires_at,
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
            },
        )

    @staticmethod
    def _consume_oauth_state_in(txn: WriteView, state: str) -> tuple[str, str, str | None] | None:
        row = txn.get(OAUTH_STATES, (state,))
        if row is None:
            return None
        txn.delete(OAUTH_STATES, (state,))
        if row["expires_at"] <= _now():
            return None  # expired: consumed (deleted) but not honored
        return row["scope_key"], row["connection_id"], row.get("return_to")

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
