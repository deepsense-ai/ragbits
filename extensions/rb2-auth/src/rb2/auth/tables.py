"""The auth module's table registry: every ``auth/*`` table, its key shape, and the schema.

Module id ``auth`` is the deliberate tenant-exception module: identity precedes tenancy, so none
of these tables are keyed by tenant — exactly as the SQL schema keyed them globally (a session
cookie or an OAuth state arrives before any tenant is known, and ``auth_users`` is what tenant
membership is *derived from*, via the provider's ``tenant_key_for``). Tenant erasure therefore never sweeps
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

# -> {email, name, picture, hd, provider, tenant_key, created_at, updated_at, roles, disabled,
#     pending?}
# One row per account — the person — refreshed on every sign-in. ``user_id`` is an **opaque
# account id** (`new_account_id`), not an address: addresses are attributes of an account and live
# in ``addresses`` (ADR 0071). That is what lets a person keep one account, one history and one
# tenant when their address changes at the issuer.
#
# ``email`` is the account's current primary address, denormalized here so the directory listing
# and the share lookup need no join; ``addresses`` is authoritative and this is maintained beside
# it. ``pending`` marks a row an operator pre-created for someone who has not signed in yet; the
# first verified sign-in clears the flag in place — the grant row IS the account row (ADR 0069,
# which this table's key change supersedes in part).
USERS = AUTH.table("users", key=("user_id",))

# -> {user_id, is_primary, verified_at, superseded_at} — every address that has ever named an
# account (ADR 0071). The address is the key, so one address is one account by construction.
#
# An address never moves between accounts. When the issuer changes someone's address the old row
# is stamped ``superseded_at`` and *keeps pointing at the same account*, and the new address is
# inserted against that account: the person is reachable under either through their linked
# identity, and the abandoned address is not free for whoever the issuer recycles it to. Handing
# an address to a genuinely different person is a release (`release_address`), never a transfer.
#
# ``verified_at`` records that ownership was once proven — by an operator provisioning a
# credential, or by the first provider to assert the address verified. It gates who the *share*
# lookup will resolve (`get_user_by_email`), not who may sign in: a pre-created grant is
# deliberately unverified and still claimable by a provider-verified sign-in.
ADDRESSES = AUTH.table("addresses", key=("address",))

# -> {user_id, linked_at} — one row per way a person can prove they are ``user_id`` (ADR 0069).
# ``(provider, subject)`` is the issuer's own opaque handle; the account it points at is shared.
# This is what makes "sign in with a password, then with Google" one account rather than two, and
# what keeps a *re*-sign-in a single point read rather than an email scan.
#
# Replicates like ``users`` does: without it a restored instance would re-link every identity from
# scratch, and a person whose email had since changed at the issuer would land on a new account.
IDENTITIES = AUTH.table("identities", key=("provider", "subject"))

# -> {user_id, user_data, provider, oauth_token, token_type, created_at, expires_at}
# One row per active session (was ``auth_sessions``); ``session_id`` is the opaque bearer in the
# browser's httponly cookie, ``user_data`` the full User model snapshotted at sign-in.
SESSIONS = AUTH.table("sessions", key=("session_id",))
# (index) -> {} — the cleanup_expired sweep order (was ``idx_auth_sessions_expires``).
# Maintained ONLY by AuthSessionStore (create/delete/cleanup).
SESSIONS_BY_EXPIRY = AUTH.table(
    "sessions_by_expiry", key=(KeyColumn("expires_at_ms", "int"), "session_id"), replicate=False
)

# -> {return_to, expires_at, code_verifier, nonce} — the server's whole memory of one redirect
# sign-in in flight (was ``auth_oauth_states``); consumed exactly once by consume_oauth_state. The
# PKCE verifier and the OIDC nonce live here rather than in the browser precisely because a value
# the browser could substitute would bind nothing. Single-use, and the instance that minted a row
# consumes it before any cohort move could matter, so it never replicates.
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
    ADDRESSES,
    IDENTITIES,
    SESSIONS,
    SESSIONS_BY_EXPIRY,
    OAUTH_STATES,
    CREDENTIALS,
]

# v3: the account key changed meaning again, and for the last time. v2 keyed ``users`` by the
# normalized verified email (ADR 0069); an address is not stable — issuers change them — so a key
# made of one silently forked a person into two accounts, with two tenants, the first time theirs
# changed and they used a second provider (ADR 0071). The key is now an opaque account id and the
# address is an attribute in ``addresses``.
#
# **No upgrade hook, on purpose**, for the same reason v2 shipped without one: every existing row
# is keyed under a rule that no longer holds, and `apply_schemas` refuses to open an older file
# rather than reading its rows under assumptions that have changed.
AUTH_SCHEMA = Schema(version=3, tables=list(_ALL))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
