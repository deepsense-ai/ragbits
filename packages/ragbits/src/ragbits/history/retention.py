"""Retention: the framework ships the mechanism, the consumer owns the policy.

A framework cannot know whose data it stores or under which rules, so nothing expires by
default — every TTL below is opt-in, set by the consumer and applied from the conversation's
last activity (``conversations.updated_at``), never from creation time.

Data classes age independently (see the README's retention section for the decisions):

- **replay** — what the user saw: ``agui_events`` rows (and the PoC path's ``messages``
  transcript), plus the ``conversation_blobs`` entitlement/mention rows that exist to serve the
  transcript's attachments. Deleting it makes the conversation invisible in the history
  sidebar's replay, nothing else.
- **memory** — what the agent needs to continue: the conversation's ``memory_journal`` rows
  plus the mirrored ``claude_sessions`` transcript and the session pointer on the conversation
  row. Deleting it makes the conversation non-resumable but still viewable.
- **usage** — ``turns``/``llm_calls`` are billing/audit data and are deliberately NOT covered
  by retention (decided 2026-07-06, task 0006). The ``conversations`` row also always stays,
  so ``conversation_stats`` keeps working over purged conversations.
- **extension data** — features like feedback/bug reports own their tables now. Retention's TTL
  purge no longer probes for them (the old ``to_regclass`` sniffing is gone); an extension that
  attaches conversation content participates in *erasure* through its ``on_erase`` hook (the
  serve app passes ``extension_erasers`` below) and owns its own aging policy otherwise.

**Erasure** (``erase_conversation``) is the deliberate, user-initiated counterpart: everything
retention spares goes too — annotations, attachment blobs, shares, every identifying field of
the registry row, and (per consumer policy) the usage rows, either re-keyed to a scrubbed
anonymous tombstone or deleted outright. The registry row itself stays behind as a
``status='deleted'`` gravestone so a run that was streaming when the DELETE landed cannot
resurrect the conversation by persisting afterwards. See the README's "Retention & data
lifecycle" for the policy trade-off.

Each conversation is purged in ONE write transaction (redb's exclusive writer replaces the old
Postgres row lock), and candidacy is re-checked inside it — a conversation a concurrent turn
revived between the sweep's scan and this transaction is skipped rather than purged.

**Replication** (@nb/adr/0038): a TTL purge replicates like any write — unless an aggregate is
the system of record, in which case it is *eviction* (``local_only=True``) and the journal is
off. An erasure — ``erase_conversation`` or ``delete_tenant`` — never replicates row by row: its
body runs with the journal off, deletes the scope's pending outbox rows, and queues one ``erase``
command the aggregate executes itself, with a tombstone.

**Eviction** (@nb/adr/0032, deepsense-ai/ragbits#156) is narrower than a purge, on
purpose, because what it removes must still be readable back from the aggregate:

- **Only after acknowledgement.** A conversation is evicted only when no envelope of it is left
  in the replication outbox (:func:`unacknowledged`) — checked inside the eviction transaction,
  under the exclusive writer, so a turn committed a moment earlier is never evicted ahead of
  its ship. That is the invariant the ADR buys: data is either local (possibly not yet
  replicated) or in the aggregate (certainly replicated), so a local miss needs no freshness
  check.
- **Only the replay class.** ``agui_events``, ``messages`` (+ its native-id index) and the
  ``conversation_blobs`` links (+ ``blob_refs``) — exactly the rows the local-first reads of
  @nb/adr/0032 supplement from the aggregate. The ``conversations`` row is left whole (its
  title included: a purge clears it as derived content, an eviction must not — a locally nulled
  title would win the merge over the aggregate's). Agent memory stays local: the memory journal
  numbers its ``seq`` from the local head, so evicting it would restart numbering and shadow the
  aggregate's rows on merge; ``claude_sessions`` is not supplemented at all. Blob bytes stay too
  (content-addressed, shared across conversations, GC'd only by erasure).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from rb2.db import Context, Database, ReadView, WriteView

from .replication import enqueue_erase
from .tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    BLOBS,
    CLAUDE_SESSIONS,
    CLAUDE_SESSIONS_BY_CONV,
    CLAUDE_SESSIONS_BY_UUID,
    CONVERSATION_BLOBS,
    CONVERSATION_SHARES,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    LLM_CALLS,
    MEMORY_JOURNAL,
    MESSAGES,
    MESSAGES_BY_NATIVE_ID,
    PENDING_SHARES,
    PENDING_SHARES_BY_EMAIL,
    REPLICATION_OUTBOX,
    SHARE_LINK_LIVE,
    SHARE_LINKS,
    SHARE_LINKS_BY_CONV,
    SHARES_BY_GRANTEE,
    TENANT_KEYED,
    TURNS,
    now_utc,
    to_us,
)

ERASE_USAGE_MODES = ("tombstone", "delete")

#: An extension's erase hook: ``hook(txn, tenant_id, conversation_id) -> {name: count}``. The
#: ``txn`` it receives is the erase transaction re-scoped to the extension's own namespace
#: (``WriteView.scoped``), so its deletions commit atomically with the core erase.
ExtensionEraser = Callable[[WriteView, str, str], dict[str, int]]


@dataclass(frozen=True)
class RetentionPolicy:
    """Consumer-set TTLs in days, measured from the conversation's last activity.

    ``None`` disables the class — the default for both: nothing is ever deleted unless the
    consumer asks for it.
    """

    replay_ttl_days: int | None = None
    memory_idle_days: int | None = None

    def enabled(self) -> bool:
        return self.replay_ttl_days is not None or self.memory_idle_days is not None


def _put_conversation(txn: WriteView, tenant_id: str, conversation_id: str, row: dict) -> None:
    txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)


def _delete_conversation_blob_rows(txn: WriteView, tenant_id: str, conversation_id: str) -> tuple[int, list[str]]:
    """Delete the conversation's ``conversation_blobs`` rows AND their ``blob_refs`` reverse
    index entries (the erase path is a documented maintainer of that index). Returns the count
    of forward rows removed and the refs they named, for the caller's blob GC."""
    refs = [key[2] for key, _ in txn.prefix(CONVERSATION_BLOBS, tenant_id, conversation_id)]
    removed = txn.delete_prefix(CONVERSATION_BLOBS, tenant_id, conversation_id)
    for ref in refs:
        txn.delete(BLOB_REFS, (tenant_id, ref, conversation_id))
    return removed, refs


def _delete_claude_sessions(
    txn: WriteView, tenant_id: str, conversation_id: str, provider_session_id: str | None
) -> int:
    """The conversation's Claude session sweep: every session id the ``claude_sessions_by_conv``
    index recorded for it (rotated ids included), plus the conversation row's current pointer
    (catches rows written before the conversation tag existed). Replicates the old SQL's
    ``conversation_id = %s OR session_id = %s`` predicate over the new key shapes."""
    session_ids = {key[2] for key, _ in txn.prefix(CLAUDE_SESSIONS_BY_CONV, tenant_id, conversation_id)}
    if provider_session_id:
        session_ids.add(provider_session_id)
    removed = 0
    for session_id in session_ids:
        removed += txn.delete_prefix(CLAUDE_SESSIONS, tenant_id, session_id)
        txn.delete_prefix(CLAUDE_SESSIONS_BY_UUID, tenant_id, session_id)
    txn.delete_prefix(CLAUDE_SESSIONS_BY_CONV, tenant_id, conversation_id)
    return removed


def _erase_content_classes(
    txn: WriteView, tenant_id: str, conversation_id: str, row: dict, *, replay: bool, memory: bool
) -> tuple[dict[str, int], list[str]]:
    """Delete the selected content classes inside the caller's write transaction.

    Shared body of retention's ``purge_conversation_data`` and ``erase_conversation`` — the
    caller owns the transaction (and the exclusive writer is the serialisation). Mutates and
    re-writes the conversation ``row`` for the fields that are themselves content (title,
    session pointer) WITHOUT bumping ``updated_at`` — the old SQL's targeted UPDATEs never
    touched it, and a purge must not push an aged-out conversation back up the sidebar.

    Returns the per-table counts and the blob refs whose ``conversation_blobs`` rows were
    removed (erase feeds them to its GC; a TTL purge deliberately does not GC blob bytes —
    mirroring the old behaviour, where only erasure deleted ``blobs`` rows).
    """
    counts = {
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "claude_sessions": 0,
        "memory_journal": 0,
    }
    refs: list[str] = []
    row_dirty = False
    if replay:
        counts["agui_events"] = txn.delete_prefix(AGUI_EVENTS, tenant_id, conversation_id)
        counts["messages"] = txn.delete_prefix(MESSAGES, tenant_id, conversation_id)
        txn.delete_prefix(MESSAGES_BY_NATIVE_ID, tenant_id, conversation_id)
        # The blob links are replay-class too: they exist to authorize downloading the
        # transcript's attachments/artifacts, so they go when the transcript goes.
        counts["conversation_blobs"], refs = _delete_conversation_blob_rows(txn, tenant_id, conversation_id)
        # The title is derived from the user's opening message — it is conversation content
        # living on the (never-deleted) registry row, so purging replay must clear it too.
        if row.get("title") is not None:
            row["title"] = None
            row_dirty = True

    if memory:
        counts["claude_sessions"] = _delete_claude_sessions(
            txn, tenant_id, conversation_id, row.get("provider_session_id")
        )
        counts["memory_journal"] = txn.delete_prefix(MEMORY_JOURNAL, tenant_id, conversation_id)
        if row.get("provider_session_id") is not None:
            row["provider_session_id"] = None
            row_dirty = True

    if row_dirty:
        _put_conversation(txn, tenant_id, conversation_id, row)
    return counts, refs


def unacknowledged(view: ReadView, tenant_id: str, conversation_id: str) -> bool:
    """Whether any queued outbox envelope still carries rows of this conversation — a ``turn`` or
    ``change`` naming it, or a conversation-less ``change`` whose rows are keyed under it
    (@nb/adr/0038: a write outside a turn may not know its conversation). While this is true the
    aggregate may not hold the conversation complete, and eviction must wait (@nb/adr/0032)."""
    for _, row in view.prefix(REPLICATION_OUTBOX):
        if row.get("tenant") != tenant_id:
            continue
        if row.get("conversation_id") == conversation_id:
            return True
        if row.get("conversation_id") is None and any(
            list(r.get("key") or [])[:2] == [tenant_id, conversation_id] for r in row.get("rows") or []
        ):
            return True
    return False


def _evict_replay_in(txn: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The eviction body: the replay rows, nothing on the conversation row (see the module doc)."""
    counts = {
        "agui_events": txn.delete_prefix(AGUI_EVENTS, tenant_id, conversation_id),
        "messages": txn.delete_prefix(MESSAGES, tenant_id, conversation_id),
    }
    txn.delete_prefix(MESSAGES_BY_NATIVE_ID, tenant_id, conversation_id)
    counts["conversation_blobs"], _refs = _delete_conversation_blob_rows(txn, tenant_id, conversation_id)
    return counts


def evict_conversation(
    db: Database, tenant_id: str, conversation_id: str, *, idle_days: float | None = None
) -> dict[str, int]:
    """Evict one conversation's replay rows from this instance — after acknowledgement only.

    One write transaction with the journal off (@nb/adr/0038): the aggregate keeps the record,
    nothing is queued. Inside it, under the exclusive writer, the conversation is skipped when a
    turn revived it within ``idle_days`` (``skipped_active``) or when any of its envelopes is
    still in the outbox (``skipped_unacknowledged``) — the ship that would make the rows safe to
    drop has not happened yet, and the next sweep sees them again.

    ``idle_days`` may be fractional (``0`` evicts as soon as acknowledged). Returns per-table
    deleted-row counts.
    """
    counts = {
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    with db.write_sync(CORE.module_id, replicate=False) as txn:
        row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is None or row["status"] == "deleted":
            return counts
        if idle_days is not None and row["updated_at"] >= now_utc() - timedelta(days=idle_days):
            counts["skipped_active"] = 1
            return counts
        if unacknowledged(txn, tenant_id, conversation_id):
            counts["skipped_unacknowledged"] = 1
            return counts
        counts.update(_evict_replay_in(txn, tenant_id, conversation_id))
    return counts


def purge_conversation_data(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    *,
    replay: bool = False,
    memory: bool = False,
    idle_days: int | None = None,
    local_only: bool = False,
) -> dict[str, int]:
    """Delete the selected data classes of one conversation, atomically.

    ``local_only`` makes the purge an **eviction** — a purge on an instance whose aggregate keeps
    the record and its own retention (@nb/adr/0038): it delegates to :func:`evict_conversation`,
    so it waits for acknowledgement, touches only the replay class, and refuses ``memory`` (not
    evictable — see the module doc).

    ``idle_days`` re-checks candidacy inside the write transaction: a conversation that a
    concurrent turn brought back inside the TTL between the sweep's scan and this transaction
    is skipped, not purged (``skipped_active`` = 1). Re-reading the row inside the exclusive
    write transaction replaces the old ``SELECT ... FOR UPDATE`` re-check.

    Returns per-table deleted-row counts. The conversation row itself and its usage rows are
    never touched here (retention keeps stats and billing intact); ``erase_conversation`` below
    is the deliberate full-erasure operation.
    """
    counts = {
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "claude_sessions": 0,
        "memory_journal": 0,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    if local_only:
        if memory:
            raise ValueError("agent memory cannot be evicted while an aggregate is configured (replay only)")
        if replay:
            counts.update(evict_conversation(db, tenant_id, conversation_id, idle_days=idle_days))
        return counts
    with db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
        row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is None or (idle_days is not None and row["updated_at"] >= now_utc() - timedelta(days=idle_days)):
            counts["skipped_active"] = 1 if idle_days is not None else 0
            return counts
        class_counts, _refs = _erase_content_classes(txn, tenant_id, conversation_id, row, replay=replay, memory=memory)
        counts.update(class_counts)
    return counts


def _erase_in(
    txn: WriteView,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str,
    extension_erasers: dict[str, ExtensionEraser] | None,
    replicating: bool,
) -> dict[str, int]:
    """The erase body, inside the caller's core-scoped write transaction. ``replicating`` is
    whether the database has an aggregate (its outbox writer is installed) — without one no
    ``erase`` command is queued (@nb/adr/0032)."""
    counts = {
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "claude_sessions": 0,
        "memory_journal": 0,
        "shares": 0,
        "share_links": 0,
        "pending_shares": 0,
        "attachment_blobs": 0,
        "turns": 0,
        "llm_calls": 0,
        "conversation": 0,
    }
    # Re-read under the exclusive writer (replaces the old FOR UPDATE re-check): a repeated
    # erase, or an id that never existed, is a clean no-op — callers translate to 404.
    row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
    if row is None or row["status"] == "deleted":
        return counts

    class_counts, attachment_refs = _erase_content_classes(
        txn, tenant_id, conversation_id, row, replay=True, memory=True
    )
    counts.update(class_counts)

    # Sharing dies with the conversation (@nb/task/0013, @nb/adr/0022): the per-person grants,
    # the org link that grants to the whole tenant, and the pending shares waiting for an
    # address to sign in. Deliberately here in erase, NOT in the shared _erase_content_classes
    # body — a TTL purge ages *content*, and a share is access-control, not content; only an
    # outright erasure revokes it. Without this, an erased id could still read as shared through
    # a stale grant that runs before the gravestone check — or, worse, resurrect as a grant when
    # a pending share is claimed later.
    for key, _ in txn.prefix(CONVERSATION_SHARES, tenant_id, conversation_id):
        txn.delete(SHARES_BY_GRANTEE, (tenant_id, key[2], conversation_id))
    counts["shares"] = txn.delete_prefix(CONVERSATION_SHARES, tenant_id, conversation_id)
    for key, _ in txn.prefix(SHARE_LINKS_BY_CONV, tenant_id, conversation_id):
        if txn.delete(SHARE_LINKS, (key[2],)):
            counts["share_links"] += 1
    txn.delete_prefix(SHARE_LINKS_BY_CONV, tenant_id, conversation_id)
    txn.delete(SHARE_LINK_LIVE, (tenant_id, conversation_id))
    for key, _ in txn.prefix(PENDING_SHARES, tenant_id, conversation_id):
        txn.delete(PENDING_SHARES_BY_EMAIL, (tenant_id, key[2], conversation_id))
    counts["pending_shares"] = txn.delete_prefix(PENDING_SHARES, tenant_id, conversation_id)

    # Extension-owned conversation data (feedback, bug reports, ...) goes through the on_erase
    # seam: each hook runs inside THIS transaction, scoped to its own table namespace, so an
    # extension's sweep commits (or aborts) atomically with the core erase. This replaces the
    # old ``to_regclass`` table probing.
    for ext_id, eraser in (extension_erasers or {}).items():
        for name, count in (eraser(txn.scoped(ext_id), tenant_id, conversation_id) or {}).items():
            counts[name] = counts.get(name, 0) + count

    # Content addressing means an attachment can be shared (same bytes uploaded in another
    # conversation): delete a blob only when no other conversation still references it. The
    # ``blob_refs`` reverse index answers that directly — this conversation's own rows are
    # already gone (_erase_content_classes deleted them with the replay class), so any
    # surviving entry under the ref belongs to another conversation.
    for ref in attachment_refs:
        if txn.prefix(BLOB_REFS, tenant_id, ref, limit=1):
            continue
        if txn.delete(BLOBS, (tenant_id, ref)):
            counts["attachment_blobs"] += 1

    if usage == "tombstone":
        # Random, not derived from the conversation id — a derivable marker could re-link the
        # rows to the conversation after the fact. Non-billing fields are scrubbed: they can
        # quote content (error), embed full payloads (raw), correlate the row with external
        # systems (provider_response_id), or name a person (actor_user_id / agent_id).
        tombstone = "deleted:" + uuid.uuid4().hex[:12]
        for key, turn_row in txn.prefix(TURNS, tenant_id, conversation_id):
            turn_row.update(error=None, raw=None, actor_user_id=None)
            txn.put(TURNS, (tenant_id, tombstone, key[2], key[3]), turn_row)
        counts["turns"] = txn.delete_prefix(TURNS, tenant_id, conversation_id)
        for key, call_row in txn.prefix(LLM_CALLS, tenant_id, conversation_id):
            call_row.update(raw=None, provider_response_id=None, agent_id=None)
            txn.put(LLM_CALLS, (tenant_id, tombstone, key[2], key[3]), call_row)
        counts["llm_calls"] = txn.delete_prefix(LLM_CALLS, tenant_id, conversation_id)
    else:
        counts["turns"] = txn.delete_prefix(TURNS, tenant_id, conversation_id)
        counts["llm_calls"] = txn.delete_prefix(LLM_CALLS, tenant_id, conversation_id)

    # The gravestone goes last: every identifying column nulled, status marks the id as
    # permanently dead so a late-persisting run cannot resurrect it. The old SQL stamped
    # ``updated_at = now()`` here, so the erase DOES count as activity — mirror it, moving the
    # ``conversations_by_updated`` index entry with the same discipline HistoryStore._touch_row
    # uses (title/provider_session_id were already nulled by the content-class step above).
    old_us = to_us(row["updated_at"])
    now = now_utc()
    row.update(status="deleted", user_id=None, agent_id=None, metadata=None, updated_at=now)
    txn.delete(CONVERSATIONS_BY_UPDATED, (tenant_id, old_us, conversation_id))
    txn.put(CONVERSATIONS_BY_UPDATED, (tenant_id, to_us(now), conversation_id), {})
    _put_conversation(txn, tenant_id, conversation_id, row)
    counts["conversation"] = 1
    # The aggregate erases the scope itself (@nb/adr/0038): nothing above was journaled (the
    # caller opened this transaction with ``replicate=False``), the conversation's queued
    # envelopes go, and one ``erase`` command follows them.
    enqueue_erase(txn, tenant_id, conversation_id, replicating=replicating)
    return counts


def erase_conversation(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str = "tombstone",
    extension_erasers: dict[str, ExtensionEraser] | None = None,
) -> dict[str, int]:
    """Erase one conversation completely — the deliberate, user-initiated "delete this chat".

    Everything retention spares goes too: the content classes (replay + memory), the attachment
    blobs the transcript references (unless another conversation still links the same bytes),
    the shares (grants, org link, pending invites), the annotations (they live in the registry
    row's metadata), every extension's conversation data (``extension_erasers``), and every
    identifying field of the registry row. ONE write transaction, like every other lifecycle
    operation.

    **The registry row stays behind as a gravestone** (``status='deleted'``, all identifying
    columns nulled) rather than being deleted: an ``/agui`` run that loaded the conversation
    before the DELETE landed would otherwise recreate the row when it persists after
    (``turn()`` → ``ensure_conversation``), resurrecting an erased conversation. The gravestone
    makes that impossible — ``turn()`` raises ``ConversationErasedError`` on it, the serve
    endpoints treat it as nonexistent, and the erased id stays permanently dead.

    ``usage`` is consumer policy for the billing rows (``turns``/``llm_calls``):

    - ``"tombstone"`` (default) — rows survive re-keyed to an anonymous ``deleted:...`` marker
      **and scrubbed down to pure billing**: ``error`` (exception strings can quote content),
      ``raw`` payloads, ``provider_response_id`` (correlates with the provider's own logs),
      ``agent_id`` and ``actor_user_id`` (names the person who drove the turn, @nb/task/0055)
      are nulled; what remains is tokens, model, provider and timestamps, so per-tenant cost
      sums stay stable and auditable while nothing links the rows to a person, a conversation
      or an external trace. The cost of that promise is real and deliberate: **per-writer
      attribution does not survive an erase**, so a shared conversation's cost split is
      answerable only while it is live. (Tombstoned rows drop out of ``conversation_stats`` —
      it starts from ``conversations`` — but keep counting in usage/cost aggregates.)
    - ``"delete"`` — rows are removed outright. The right choice once an external observability
      stack is the system of record for usage analytics; until that decision lands, tombstone
      is the safe default.

    ``extension_erasers`` maps extension id → its ``on_erase`` hook (the serve app passes
    ``{ext_id: ext.on_erase}``); each runs inside the erase transaction, scoped to its own
    namespace, and its counts are merged into the returned report.

    Returns per-table counts; ``counts["conversation"] == 0`` means the conversation did not
    exist or was already erased (callers translate that to 404) — a repeated erase is a clean
    no-op.
    """
    if usage not in ERASE_USAGE_MODES:
        raise ValueError(f"usage must be one of {ERASE_USAGE_MODES}, got {usage!r}")
    with db.write_sync(CORE.module_id, replicate=False) as txn:
        return _erase_in(
            txn,
            tenant_id,
            conversation_id,
            usage=usage,
            extension_erasers=extension_erasers,
            replicating=db.outbox_writer is not None,
        )


async def aerase_conversation(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str = "tombstone",
    extension_erasers: dict[str, ExtensionEraser] | None = None,
) -> dict[str, int]:
    """Async surface of :func:`erase_conversation` for event-loop callers — one write
    transaction on a worker thread, queued through the database's fair writer gate."""
    if usage not in ERASE_USAGE_MODES:
        raise ValueError(f"usage must be one of {ERASE_USAGE_MODES}, got {usage!r}")
    return await db.awrite(
        lambda txn: _erase_in(
            txn,
            tenant_id,
            conversation_id,
            usage=usage,
            extension_erasers=extension_erasers,
            replicating=db.outbox_writer is not None,
        ),
        CORE.module_id,
        replicate=False,
    )


def _candidates(db: Database, ttl_days: float, tenant_id: str | None) -> list[tuple[str, str]]:
    """(tenant_id, conversation_id) pairs whose last activity is older than the TTL (optionally
    one tenant's), gravestones excluded (they have no content left to age out)."""
    cutoff = now_utc() - timedelta(days=ttl_days)
    with db.read() as view:
        rows = view.prefix(CONVERSATIONS, tenant_id) if tenant_id is not None else view.prefix(CONVERSATIONS)
        return [(key[0], key[1]) for key, row in rows if row["status"] != "deleted" and row["updated_at"] < cutoff]


def purge(
    db: Database,
    policy: RetentionPolicy,
    *,
    tenant_id: str | None = None,
    dry_run: bool = False,
    local_only: bool = False,
) -> dict[str, int]:
    """Apply the policy across (one tenant's or all) conversations; returns a deletion report.

    ``dry_run`` reports how many conversations each class would touch without deleting anything —
    always run it first when trying a new policy. ``local_only`` (pass it when an aggregate is
    configured) makes the purge eviction: the aggregate keeps the record, nothing is queued, only
    acknowledged conversations go (``skipped_unacknowledged`` counts the rest), and a policy with
    ``memory_idle_days`` is refused — memory is not evictable (see the module doc).
    """
    if local_only and policy.memory_idle_days is not None:
        raise ValueError("memory_idle_days cannot be applied as eviction: agent memory stays local")
    report = {
        "replay_conversations": 0,
        "memory_conversations": 0,
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "claude_sessions": 0,
        "memory_journal": 0,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    replay_due = _candidates(db, policy.replay_ttl_days, tenant_id) if policy.replay_ttl_days is not None else []
    memory_due = _candidates(db, policy.memory_idle_days, tenant_id) if policy.memory_idle_days is not None else []
    report["replay_conversations"] = len(replay_due)
    report["memory_conversations"] = len(memory_due)
    if dry_run:
        return report

    # Re-check age inside each conversation's write transaction (idle_days): a turn landing
    # between the scan above and the transaction bumps updated_at to now, which fails any
    # positive TTL — the smallest applicable TTL is therefore an exact raced-back-to-active
    # detector.
    memory_keys = set(memory_due)
    for key in replay_due:
        both = key in memory_keys
        guard = min(policy.replay_ttl_days, policy.memory_idle_days) if both else policy.replay_ttl_days
        counts = purge_conversation_data(db, *key, replay=True, memory=both, idle_days=guard, local_only=local_only)
        memory_keys.discard(key)
        for table, n in counts.items():
            report[table] += n
    for key in sorted(memory_keys):  # memory-only candidates (shorter replay TTL or none)
        counts = purge_conversation_data(
            db, *key, memory=True, idle_days=policy.memory_idle_days, local_only=local_only
        )
        for table, n in counts.items():
            report[table] += n
    return report


def delete_tenant(db: Database, tenant_id: str) -> dict[str, int]:
    """Remove every core row of one tenant — the GDPR-style tenant deletion (and the test
    suite's cleanup primitive). ONE unrestricted write transaction.

    Core tables only, deliberately: extension tables are the extensions' own namespaces, swept
    through their own seams (a tenant-level extension hook is a follow-up); this function must
    not need to know which extensions exist. ``share_links`` is token-keyed (the one core table
    not led by tenant), so its rows are found through ``share_links_by_conv`` before the
    prefix sweep removes that index. Returns ``{table: deleted_count}``.

    Replication-wise this is one ``erase`` of the tenant (@nb/adr/0038): the body is not
    journaled, the tenant's queued envelopes are dropped, and the aggregate sweeps its own copy.
    """
    counts: dict[str, int] = {}
    # Unrestricted: tenant erasure is infrastructure, like schema DDL.
    with db.write_sync(replicate=False) as txn:
        share_links = 0
        for key, _ in txn.prefix(SHARE_LINKS_BY_CONV, tenant_id):
            if txn.delete(SHARE_LINKS, (key[2],)):
                share_links += 1
        counts[SHARE_LINKS.name] = share_links
        for table in TENANT_KEYED:
            counts[table.name] = txn.delete_prefix(table, tenant_id)
        enqueue_erase(txn, tenant_id, replicating=db.outbox_writer is not None)
    return counts
