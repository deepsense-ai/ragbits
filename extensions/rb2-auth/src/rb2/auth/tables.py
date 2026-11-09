"""The auth module's table registry: every ``auth/*`` table, its key shape, and the schema.

Module id ``auth`` is the deliberate tenant-exception module: identity precedes tenancy, so none
of these tables are keyed by tenant — exactly as the SQL schema keyed them globally (a session
cookie or an OAuth state arrives before any tenant is known, and ``auth_users`` is what tenant
membership is *derived from*, via the provider's ``tenant_key_for``). Tenant erasure therefore cannot
prefix-sweep this namespace: ``session_store.erase_tenant`` finds a tenant's accounts by the
``tenant_key`` on their ``users`` row and removes every row naming them.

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
#     pending?, group_roles?}
# ``group_roles`` (ADR 0237) is ``{provider: {"roles": [...], "synced_at": datetime}}``: the roles a
# sign-in provider's group mapping derived at that provider's last sign-in, kept apart from ``roles``
# — which only an operator writes — so that no sign-in ever overwrites an operator's decision.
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

# -> {user_id, linked_at, issuer?, email?, method?, linked_by?} — one row per way a person can prove
# they are ``user_id``. ``(provider, subject)`` is the sign-in provider's name and the issuer's own
# opaque handle; the account it points at is shared. Since ADR 0237 this row is the *only* thing a
# sign-in reaches an existing account through: an address never joins two identities by itself.
#
# The optional fields arrived with ADR 0237 and are absent on older rows, which read unchanged.
# ``issuer`` is the ``iss`` the identity was first seen under, pinned so a provider name re-pointed
# at another issuer cannot reach the accounts its subjects happen to collide with (an older row
# adopts the issuer of its next sign-in). ``email`` is the address this identity last asserted —
# what an issuer-side rename supersedes. ``method`` says how the row came to be: ``sign_in`` (first
# sight, a new account), ``grant`` (an operator's pre-created account or link grant), ``link`` (the
# signed-in person), ``admin`` (an operator); absent reads as from before the record. ``linked_by``
# names who decided, where someone did.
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

# -> {user_id, created_at, expires_at, created_by} — an operator's one-time permission for the next
# verified sign-in through ``provider`` asserting ``address`` to be linked to ``user_id`` (ADR 0237).
# The authorized operation that replaces linking by address: it names the provider and the address,
# expires, and is consumed by the sign-in it admits. The address need not be one the account holds —
# a person moving from one issuer to another usually arrives under a new one. Not replicated: a grant
# is short-lived, and a restored instance that lost one costs an operator one more grant, not access.
LINK_GRANTS = AUTH.table("link_grants", key=("provider", "address"), replicate=False)

_ALL = [
    USERS,
    ADDRESSES,
    IDENTITIES,
    LINK_GRANTS,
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
#
# ADR 0237 adds ``link_grants`` and optional fields on ``identities`` and ``users`` without a version
# bump: nothing existing is re-keyed or rewritten, a v3 file opens as it is, and the new table is
# created empty at boot like every declared table.
AUTH_SCHEMA = Schema(version=3, tables=list(_ALL))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
