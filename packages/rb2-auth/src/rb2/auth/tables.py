"""The auth module's table registry: every ``auth/*`` table, its key shape, and the schema.

Module id ``auth`` is the deliberate tenant-exception module: identity precedes tenancy, so none
of these tables are keyed by tenant — exactly as the SQL schema keyed them globally (a session
cookie or an OAuth state arrives before any tenant is known, and ``auth_users`` is what tenant
membership is *derived from*, via ``derive_tenant_key``). Tenant erasure therefore never sweeps
this namespace.

Keys are order-preserving tuples (see ``rb2.db.keys``); each table declares its key columns in
key order (``key=``), and the comments give the value shape and what each table replaces.
Secondary-index tables are marked ``(index)`` — each has exactly ONE maintaining store method,
named here, and callers never write them directly. Users and sessions replicate to the aggregate
store (@nb/adr/0036; encryption at rest is @nb/task/0087); the indexes and the single-use OAuth
states opt out.

Timestamps: row values carry aware ``datetime`` objects (msgpack timestamps); index keys that
sort by time carry epoch milliseconds (``to_ms``), because keys must be tuple-encodable ints.
"""

from __future__ import annotations

from datetime import datetime, timezone

from rb2.db import KeyColumn, ModuleHandle, Schema

AUTH = ModuleHandle("auth")

# -> {email, name, picture, hd, provider, tenant_key, email_verified, created_at, updated_at}
# One row per known user, refreshed on every sign-in (was ``auth_users`` + ON CONFLICT upsert).
USERS = AUTH.table("users", key=("user_id",))
# (index) -> {updated_at, email_verified} — the invite-by-email lookup (was
# ``idx_auth_users_email`` on lower(email)). Maintained ONLY by AuthSessionStore.upsert_user
# (which deletes the stale entry when a user's email changes).
USERS_BY_EMAIL = AUTH.table("users_by_email", key=("email_lower", "user_id"), replicate=False)

# -> {user_id, user_data, provider, oauth_token, token_type, created_at, expires_at}
# One row per active session (was ``auth_sessions``); ``session_id`` is the opaque bearer in the
# browser's httponly cookie, ``user_data`` the full User model snapshotted at sign-in.
SESSIONS = AUTH.table("sessions", key=("session_id",))
# (index) -> {} — the cleanup_expired sweep order (was ``idx_auth_sessions_expires``).
# Maintained ONLY by AuthSessionStore (create/delete/cleanup).
SESSIONS_BY_EXPIRY = AUTH.table(
    "sessions_by_expiry", key=(KeyColumn("expires_at_ms", "int"), "session_id"), replicate=False
)

# -> {return_to, expires_at} — short-lived CSRF states for the OAuth2 round trip (was
# ``auth_oauth_states``); consumed exactly once by consume_oauth_state. A single-use nonce: the
# instance that minted it consumes it before any cohort move could matter, so it never replicates.
OAUTH_STATES = AUTH.table("oauth_states", key=("state",), replicate=False)

_ALL = [
    USERS,
    USERS_BY_EMAIL,
    SESSIONS,
    SESSIONS_BY_EXPIRY,
    OAUTH_STATES,
]

AUTH_SCHEMA = Schema(version=1, tables=list(_ALL))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
