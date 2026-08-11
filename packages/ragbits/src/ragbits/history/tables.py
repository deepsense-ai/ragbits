"""The core module's table registry: every ``core/*`` table, its key shape, and the schema.

One place to see the whole data model. Keys are order-preserving tuples (see ``rb2.db.keys``);
the comments give the tuple shape and what the table replaces. Secondary-index tables are marked
``(index)`` — each has exactly ONE maintaining store method, named here, and callers never write
them directly.

Timestamps: row values carry aware ``datetime`` objects (msgpack timestamps); index keys that
sort by time carry epoch MICROseconds (``to_us``), because keys must be tuple-encodable ints —
microseconds so two datetime-resolution instants can never tie in a key and fall back to
ordering by the trailing component.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rb2.db import ModuleHandle, Schema, TableSpec

CORE = ModuleHandle("core")

# (tenant, conversation_id) -> {sdk, user_id, agent_id, status, title, provider_session_id,
#                               metadata, created_at, updated_at}
CONVERSATIONS = CORE.table("conversations")
# (index) (tenant, updated_at_ms, conversation_id) -> {} — the list_conversations ordering.
# Maintained ONLY by HistoryStore._touch_row.
CONVERSATIONS_BY_UPDATED = CORE.table("conversations_by_updated")

# (tenant, conversation_id, seq) -> {turn_index, run_id, event_type, event, created_at}
AGUI_EVENTS = CORE.table("agui_events")

# (tenant, conversation_id, seq) -> {turn_index, sdk, sdk_version, agent_id, role, provider,
#                                    model, native_id, text_content, native, extras, created_at}
MESSAGES = CORE.table("messages")
# (index) (tenant, conversation_id, native_id) -> {seq} — the native-id dedup (was a partial
# unique index). Maintained ONLY by HistoryStore._append_message_rows.
MESSAGES_BY_NATIVE_ID = CORE.table("messages_by_native_id")

# (tenant, conversation_id, turn_index, sub) -> {sdk, provider, model, input_tokens, ...,
#                                                status, error, raw, actor_user_id, created_at}
# ``sub`` disambiguates multiple rows per turn (SQL never constrained one row per turn_index).
TURNS = CORE.table("turns")

# (tenant, conversation_id, turn_index, call_index) -> {sdk, provider, model, agent_id,
#     provider_response_id, input_tokens, output_tokens, cached_tokens, cache_write_tokens, raw,
#     created_at}
LLM_CALLS = CORE.table("llm_calls")

# (tenant, blob_ref) -> {media_type, byte_size, storage, uri, data, created_at}
BLOBS = CORE.table("blobs")
# (tenant, conversation_id, blob_ref) -> {link: bool, mention: bool, created_at}
# ``link`` = the server materialized this blob for this conversation (grants download access);
# ``mention`` = the ref merely appears in payload text (NEVER grants access; exists for GC).
CONVERSATION_BLOBS = CORE.table("conversation_blobs")
# (index) (tenant, blob_ref, conversation_id) -> {} — reverse of conversation_blobs, the GC's
# "is this blob still referenced anywhere" check. Maintained ONLY by AguiStore._record_blob_refs
# and the erase path.
BLOB_REFS = CORE.table("blob_refs")

# (tenant, session_id, project_key, subpath, entry_seq) -> {entry_uuid, entry, conversation_id,
#                                                           created_at}
# session_id FIRST (unlike the SQL index) so erasure's by-session sweep is one prefix delete.
CLAUDE_SESSIONS = CORE.table("claude_sessions")
# (index) (tenant, session_id, project_key, subpath, entry_uuid) -> {} — per-entry uuid dedup
# (was a partial unique index). Maintained ONLY by RedbSessionStore.
CLAUDE_SESSIONS_BY_UUID = CORE.table("claude_sessions_by_uuid")
# (index) (tenant, conversation_id, session_id) -> {} — the conversation-scoped sweep for
# rotated session ids. Maintained ONLY by RedbSessionStore.
CLAUDE_SESSIONS_BY_CONV = CORE.table("claude_sessions_by_conv")

# (tenant, conversation_id, seq) -> {kind: "entry"|"checkpoint", sdk, sdk_version,
#                                    payload: bytes, created_at}
MEMORY_JOURNAL = CORE.table("memory_journal")

# (tenant, conversation_id, grantee_user_id) -> {permission, granted_by, seen_at, created_at}
CONVERSATION_SHARES = CORE.table("conversation_shares")
# (index) (tenant, grantee_user_id, conversation_id) -> {} — the "shared with me" scan.
# Maintained ONLY by ConversationShareStore.
SHARES_BY_GRANTEE = CORE.table("shares_by_grantee")

# (token,) -> {tenant_id, conversation_id, created_by, permission, revoked_at, created_at}
# The one core table NOT keyed by tenant: the token is a global capability handle (mirrors the
# SQL primary key); resolve_link checks the row's tenant before answering.
SHARE_LINKS = CORE.table("share_links")
# (index) (tenant, conversation_id, token) -> {} — all links ever minted for a conversation.
SHARE_LINKS_BY_CONV = CORE.table("share_links_by_conv")
# (tenant, conversation_id) -> {token} — THE live link (structurally at most one; replaces the
# partial unique index). Maintained ONLY by ConversationShareStore.
SHARE_LINK_LIVE = CORE.table("share_link_live")

# (tenant, conversation_id, email) -> {permission, granted_by, expires_at, created_at}
PENDING_SHARES = CORE.table("pending_shares")
# (index) (tenant, email, conversation_id) -> {} — the claim-by-email scan.
PENDING_SHARES_BY_EMAIL = CORE.table("pending_shares_by_email")

_ALL = [
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    AGUI_EVENTS,
    MESSAGES,
    MESSAGES_BY_NATIVE_ID,
    TURNS,
    LLM_CALLS,
    BLOBS,
    CONVERSATION_BLOBS,
    BLOB_REFS,
    CLAUDE_SESSIONS,
    CLAUDE_SESSIONS_BY_UUID,
    CLAUDE_SESSIONS_BY_CONV,
    MEMORY_JOURNAL,
    CONVERSATION_SHARES,
    SHARES_BY_GRANTEE,
    SHARE_LINKS,
    SHARE_LINKS_BY_CONV,
    SHARE_LINK_LIVE,
    PENDING_SHARES,
    PENDING_SHARES_BY_EMAIL,
]

CORE_SCHEMA = Schema(version=1, tables=[TableSpec(t.name) for t in _ALL])

#: Tables whose keys start with tenant_id — what tenant erasure prefix-deletes. SHARE_LINKS is
#: the documented exception (token-keyed); delete_tenant handles it via SHARE_LINKS_BY_CONV.
TENANT_KEYED = [t for t in _ALL if t is not SHARE_LINKS]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_us(dt: datetime) -> int:
    """Epoch microseconds, exact — full ``datetime`` resolution, so index keys never tie for
    distinct instants (milliseconds could, misordering same-ms activity bursts)."""
    return (dt - _EPOCH) // timedelta(microseconds=1)
