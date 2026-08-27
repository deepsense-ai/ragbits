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
store (ADR 0031; encryption at rest is #256); the indexes and the single-use OAuth
states opt out.

Timestamps: row values carry aware ``datetime`` objects (msgpack timestamps); index keys that
sort by time carry epoch milliseconds (``to_ms``), because keys must be tuple-encodable ints.
"""

from __future__ import annotations

from datetime import datetime, timezone

from rb2.db import KeyColumn, ModuleHandle, Schema

AUTH = ModuleHandle("auth")

# -> {email, name, picture, hd, provider, tenant_key, email_verified, created_at, updated_at,
#     roles, disabled, pending?}
# One row per known user, refreshed on every sign-in (was ``auth_users`` + ON CONFLICT upsert).
# ``pending`` marks a row an operator pre-created for someone who has not signed in yet; the first
# sign-in from that address adopts its access and deletes it (AuthSessionStore.create_pending_user).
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

# -> {username, password_hash, must_change_password, created_at, updated_at, password_changed_at}
# The local `password` provider's credential, deliberately NOT a column on the profile row: every
# read of `users` fans out — `list_users` serializes it to the launcher, which relays it to a
# browser, and `_upsert_user_in` rewrites it on every sign-in. A hash on that row is one careless
# `**row` away from the wire, and one careless upsert away from being clobbered by a profile
# refresh. A separate table keyed the same way costs one extra point read on the one path that
# needs it (login) and nothing anywhere else.
#
# Replicates for the same reason `users` does: it is durable project state an instance must not be
# the only holder of, and it is what the encryption-at-rest plan (#256) has to cover. An
# argon2id digest is not a secret the way a bearer token is, but it is offline-attackable, so it
# belongs behind that plan rather than beside it.
CREDENTIALS = AUTH.table("credentials", key=("user_id",))

_ALL = [
    USERS,
    USERS_BY_EMAIL,
    SESSIONS,
    SESSIONS_BY_EXPIRY,
    OAUTH_STATES,
    CREDENTIALS,
]

# Still v1 with `credentials` added: the version stamps the *row format*, and `apply_schemas`
# creates every declared table whatever the stamp says (see `rb2.db.schema`). No existing row
# changed shape, so there is nothing for an upgrade hook to rewrite — bumping would only demand a
# no-op hook and refuse to boot without one.
AUTH_SCHEMA = Schema(version=1, tables=list(_ALL))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
