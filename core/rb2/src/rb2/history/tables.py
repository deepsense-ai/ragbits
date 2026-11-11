"""The core module's table registry: every ``core/*`` table, its key shape, and the schema.

One place to see the whole data model. Keys are order-preserving tuples (see ``rb2.db.keys``);
each table declares its key columns in key order (``key=``), and the comments give the value shape
and what the table replaces. Secondary-index tables are marked ``(index)`` — each has exactly ONE
maintaining store method, named here, and callers never write them directly. Every table
replicates to the aggregate store (ADR 0031) except the derived indexes, which opt out with
``replicate=False`` — the aggregate builds its own — and the replication outbox, which is the
queue replication runs through rather than data to replicate.

Timestamps: row values carry aware ``datetime`` objects (msgpack timestamps); index keys that
sort by time carry epoch MICROseconds (``to_us``), because keys must be tuple-encodable ints —
microseconds so two datetime-resolution instants can never tie in a key and fall back to
ordering by the trailing component.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rb2.db import KeyColumn, ModuleHandle, Schema

CORE = ModuleHandle("core")

# -> {sdk, user_id, agent_id, status, title, provider_session_id, metadata, created_at, updated_at,
#     parent_conversation_id}
# ``parent_conversation_id`` is the conversation this one was started from (ADR 0261): set once, on
# the insert, and absent on rows written before the field existed — readers use ``row.get``.
CONVERSATIONS = CORE.table("conversations", key=("tenant", "conversation_id"))
# (index) -> {} — the list_conversations ordering. Maintained ONLY by HistoryStore._touch_row.
CONVERSATIONS_BY_UPDATED = CORE.table(
    "conversations_by_updated",
    key=("tenant", KeyColumn("updated_at_us", "int"), "conversation_id"),
    replicate=False,
)
# (index) -> {} — a parent conversation's children (ADR 0261), what core offers as the parent's
# dependents on erase. Written ONLY by HistoryStore._ensure_conversation_in, on the insert that names
# a parent; an erased child's entry goes with it (retention._erase_one_in). A parent's erase leaves
# its children's entries: they name a gravestone, which nothing resolves.
CONVERSATIONS_BY_PARENT = CORE.table(
    "conversations_by_parent",
    key=("tenant", "parent_conversation_id", "conversation_id"),
    replicate=False,
)

# -> {turn_index, run_id, event_type, event, created_at}
AGUI_EVENTS = CORE.table("agui_events", key=("tenant", "conversation_id", KeyColumn("seq", "int")))

# -> {turn_index, sdk, sdk_version, agent_id, role, provider, model, native_id, text_content,
#     native, extras, created_at}
MESSAGES = CORE.table("messages", key=("tenant", "conversation_id", KeyColumn("seq", "int")))
# (index) -> {seq} — the native-id dedup (was a partial unique index). Maintained ONLY by
# HistoryStore._append_message_rows.
MESSAGES_BY_NATIVE_ID = CORE.table(
    "messages_by_native_id", key=("tenant", "conversation_id", "native_id"), replicate=False
)

#: A turn's ``status`` that means the adapter could harvest nothing — an agent function ended
#: without yielding its result handle, so the reply reached the user but no memory and no usage
#: were recovered. Named here, beside the row it lives in, because the serve layer writes it and
#: ``rb2-analytics`` counts it: a loose string on either side could drift without failing.
#: (The other values — ``ok``, ``error``, ``cancelled`` — are written and read within one package.)
TURN_STATUS_UNHARVESTED = "unharvested"

# -> {sdk, provider, model, input_tokens, ..., status, error, raw, actor_user_id, created_at}
# ``sub`` disambiguates multiple rows per turn (SQL never constrained one row per turn_index).
TURNS = CORE.table(
    "turns",
    key=("tenant", "conversation_id", KeyColumn("turn_index", "int"), KeyColumn("sub", "int")),
)

# -> {sdk, provider, model, agent_id, provider_response_id, input_tokens, output_tokens,
#     cached_tokens, cache_write_tokens, reported_cost_usd, raw, purpose, at, duration_ms,
#     created_at, cost_usd, price_ref}
# The last two are stamped at write time (ADR 0124); rows from before the stamp have neither key.
LLM_CALLS = CORE.table(
    "llm_calls",
    key=(
        "tenant",
        "conversation_id",
        KeyColumn("turn_index", "int"),
        KeyColumn("call_index", "int"),
    ),
)

# -> {media_type, byte_size, storage, uri, data, created_at}
# Replicates as metadata; the bytes travel through the blob store, not the row (ADR 0031).
BLOBS = CORE.table("blobs", key=("tenant", "blob_ref"))
# -> {link: bool, mention: bool, created_at}
# ``link`` = the server materialized this blob for this conversation (grants download access);
# ``mention`` = the ref merely appears in payload text (NEVER grants access; exists for GC).
CONVERSATION_BLOBS = CORE.table("conversation_blobs", key=("tenant", "conversation_id", "blob_ref"))
# (index) -> {} — reverse of conversation_blobs, the GC's "is this blob still referenced
# anywhere" check. Maintained ONLY by AguiStore._record_blob_refs and the erase path.
BLOB_REFS = CORE.table("blob_refs", key=("tenant", "blob_ref", "conversation_id"), replicate=False)

# -> {entry_uuid, entry, conversation_id, created_at}
# session_id FIRST (unlike the SQL index) so erasure's by-session sweep is one prefix delete.
CLAUDE_SESSIONS = CORE.table(
    "claude_sessions",
    key=("tenant", "session_id", "project_key", "subpath", KeyColumn("entry_seq", "int")),
)
# (index) -> {} — per-entry uuid dedup (was a partial unique index). Maintained ONLY by
# RedbSessionStore.
CLAUDE_SESSIONS_BY_UUID = CORE.table(
    "claude_sessions_by_uuid",
    key=("tenant", "session_id", "project_key", "subpath", "entry_uuid"),
    replicate=False,
)
# (index) -> {} — the conversation-scoped sweep for rotated session ids. Maintained ONLY by
# RedbSessionStore.
CLAUDE_SESSIONS_BY_CONV = CORE.table(
    "claude_sessions_by_conv", key=("tenant", "conversation_id", "session_id"), replicate=False
)

# -> {content_type, size, data: bytes, created_at}
# Owner-scoped file bytes behind ``rb2.core.files.DatabaseFileStorage`` — the database-backed
# ``FileStorage`` (ADR 0117). Distinct from BLOBS on purpose: a blob is content-addressed and
# entitled through a conversation; a file is *named* by its owner and reachable through whichever
# feature keyed it (a skill bundle, a generated report). Maintained ONLY by DatabaseFileStorage.
FILES = CORE.table("files", key=("tenant", "owner_id", "key"))

# -> {kind: "entry"|"checkpoint", sdk, sdk_version, payload: bytes, created_at}
MEMORY_JOURNAL = CORE.table("memory_journal", key=("tenant", "conversation_id", KeyColumn("seq", "int")))

# -> {turn_id, tenant, conversation_id, rows: [{table, key, value|None}], blob_refs, created_at}
# The replication outbox (ADR 0027): one row per committed turn, written in the turn's own
# transaction with every replicating row the turn wrote (the turn envelope), deleted when the
# aggregate acknowledges it. ``id`` is monotonic so a drain ships turns in commit order
# (ADR 0030). Not keyed by tenant — the drain reads it whole — and not itself replicating:
# it is the mechanism, not a primary table. Maintained ONLY by ``history.replication``.
REPLICATION_OUTBOX = CORE.table("replication_outbox", key=(KeyColumn("id", "int"),), replicate=False)

_ALL = [
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CONVERSATIONS_BY_PARENT,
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
    FILES,
    MEMORY_JOURNAL,
    REPLICATION_OUTBOX,
]

CORE_SCHEMA = Schema(version=1, tables=list(_ALL))

#: Tables whose keys start with tenant_id — what tenant erasure prefix-deletes.
#: REPLICATION_OUTBOX is id-keyed and outlives any one tenant's rows on purpose: a queued turn of
#: an erased tenant still ships, and the aggregate applies its own erasure. An extension's tables
#: are its own; they are swept through its ``on_tenant_erase`` hook, never from this list.
TENANT_KEYED = [t for t in _ALL if t is not REPLICATION_OUTBOX]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_us(dt: datetime) -> int:
    """Epoch microseconds, exact — full ``datetime`` resolution, so index keys never tie for
    distinct instants (milliseconds could, misordering same-ms activity bursts)."""
    return (dt - _EPOCH) // timedelta(microseconds=1)
