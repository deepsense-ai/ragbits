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
  row. Deleting it makes the conversation non-resumable but still viewable. This class has a
  second, finer grain: ``journal_idle_days`` prunes the journal rows *behind* the K-th newest
  checkpoint rather than taking the whole class, keeping the conversation resumable and paying
  for it in rewind depth (ADR 0109). It must be the shorter of the two — the prune is a stage on
  the way to the class delete, not an alternative to it, and a conversation old enough for both
  simply loses the whole journal.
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

**Replication** (ADR 0033): a TTL purge replicates like any write — unless an aggregate is
the system of record, in which case it is *eviction* (``local_only=True``) and the journal is
off. An erasure — ``erase_conversation`` or ``delete_tenant`` — does not replicate its deletions row by
row: its body runs with the journal off, deletes the scope's pending outbox rows, and queues one
``erase`` command the aggregate executes itself, with a tombstone. What the command *does* carry is
the rows the erase kept — the gravestone, the re-keyed usage rows, an extension's retained records
— because the aggregate's erase clears the whole scope and would otherwise end an erasure holding
less than this instance does (ADR 0063).

**Eviction** (ADR 0027, deepsense-ai/ragbits#156) is narrower than a purge, on
purpose, because what it removes must still be readable back from the aggregate:

- **Only after acknowledgement.** A conversation is evicted only when no envelope of it is left
  in the replication outbox (:func:`unacknowledged`) — checked inside the eviction transaction,
  under the exclusive writer, so a turn committed a moment earlier is never evicted ahead of
  its ship. That is the invariant the ADR buys: data is either local (possibly not yet
  replicated) or in the aggregate (certainly replicated), so a local miss needs no freshness
  check.
- **Only the replay class.** ``agui_events``, ``messages`` (+ its native-id index) and the
  ``conversation_blobs`` links (+ ``blob_refs``) — exactly the rows the local-first reads of
  ADR 0027 supplement from the aggregate. The ``conversations`` row is left whole (its
  title included: a purge clears it as derived content, an eviction must not — a locally nulled
  title would win the merge over the aggregate's). Agent memory stays local: the memory journal
  numbers its ``seq`` from the local head, so evicting it would restart numbering and shadow the
  aggregate's rows on merge; ``claude_sessions`` is not supplemented at all. Blob bytes stay too
  (content-addressed, shared across conversations, GC'd only by erasure).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

from rb2.db import Context, Database, ReadView, WriteView

from . import host_schema as hs
from .checkpoints import discard_conversation_in
from .host_schema import CHECKPOINTS_BY_CONVERSATION
from .memory_journal import prune_superseded
from .replication import enqueue_erase
from .tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    BLOBS,
    CLAUDE_SESSIONS,
    CLAUDE_SESSIONS_BY_CONV,
    CLAUDE_SESSIONS_BY_UUID,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CONVERSATIONS_BY_PARENT,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    LLM_CALLS,
    MEMORY_JOURNAL,
    MESSAGES,
    MESSAGES_BY_NATIVE_ID,
    REPLICATION_OUTBOX,
    TENANT_KEYED,
    TURNS,
    now_utc,
    to_us,
)

ERASE_USAGE_MODES = ("tombstone", "delete")

#: Why a conversation's replay is gone, stamped on the row as ``replay_removal_reason`` (ADR 0061).
#: One value so far — a retention TTL swept it. An open set: a reader that meets a reason it does
#: not know reports it rather than deciding the transcript was never there.
REMOVAL_RETENTION = "retention"


@dataclass(frozen=True)
class Erased:
    """What an extension's erase hook did: the rows it removed, and the rows it *kept*.

    Keeping is a real answer — a bug report is an operational record with its own triage
    lifecycle, so erasure scrubs it rather than deleting it. Saying so matters because the
    aggregate cannot see the difference: its erase deletes everything in the scope, and a row the
    instance kept is a row the two copies would then disagree about (ADR 0063). A survivor is a
    ``{"table": "<module>/<table>", "key": [...], "value": {...}}`` row as it now stands, which
    the erase command carries so the aggregate can put it back after clearing the scope.
    """

    counts: dict[str, int]
    survivors: list[dict] = field(default_factory=list)


#: An extension's erase hook: ``hook(txn, tenant_id, conversation_id)``, returning :class:`Erased`
#: — or a bare ``{name: count}`` from a hook that keeps nothing. The ``txn`` it receives is the
#: erase transaction re-scoped to the extension's own namespace (``WriteView.scoped``), so its
#: deletions commit atomically with the core erase.
ExtensionEraser = Callable[[WriteView, str, str], "dict[str, int] | Erased | None"]


@dataclass(frozen=True)
class DependentConversation:
    """A conversation an extension derived from another one and can name on request.

    ``kind`` is the extension's own word for the relation (core never interprets it) and ``title``
    what a person should read when asked whether to erase it too. The id is bare: a dependent
    lives in the source's tenant by construction.
    """

    conversation_id: str
    kind: str
    title: str | None = None


#: An extension's discovery hook: ``hook(view, tenant_id, conversation_id)`` → the conversations it
#: derived from that one. Read-only, answered from the extension's own index. Core owns the safety
#: rules (same owner, bounds), so a hook only *names* ids (ADR 0184).
DependentsFinder = Callable[[ReadView, str, str], list[DependentConversation]]

#: The ``kind`` of a dependent core itself names: a conversation started from the one being erased
#: (ADR 0261). Offered beside the extensions' kinds, under the same rules.
CHILD_DEPENDENT_KIND = "child"


def child_conversations(view: ReadView, tenant_id: str, conversation_id: str) -> list[DependentConversation]:
    """Core's own dependents finder: the conversations that name ``conversation_id`` as their
    parent (ADR 0261), from the ``conversations_by_parent`` index. Like an extension's hook it only
    names ids; :func:`find_dependents` drops the ones already erased and applies the owner and size
    rules. Children only — a child's own children are not followed, as depth is one."""
    found: list[DependentConversation] = []
    for key, _ in view.prefix(CONVERSATIONS_BY_PARENT, tenant_id, conversation_id):
        child = view.get(CONVERSATIONS, (tenant_id, key[2]))
        title = child.get("title") if child is not None else None
        found.append(DependentConversation(key[2], CHILD_DEPENDENT_KIND, title))
    return found


#: Most dependents one erase will take along. Past it the whole erase is refused, never trimmed:
#: leaving a copy behind silently is the one outcome the user asked to avoid.
MAX_ERASE_DEPENDENTS = 256

#: Who may be taken along: ``owned(user_id)`` of a dependent's registry row. The serve layer passes
#: the caller's own ownership rule, so a dependent counts as the owner's exactly when the caller
#: could erase it alone; left out, a dependent must carry the source's ``user_id``.
DependentOwnership = Callable[[str | None], bool]


class ErasureRefused(Exception):
    """An erase with dependents that core will not carry out: a dependent owned by someone else,
    more of them than :data:`MAX_ERASE_DEPENDENTS`, or a set that no longer matches the one the
    owner was shown. Raised inside the erase transaction, so nothing — the source included — is
    erased; the listing raises it too, for the same set, so the owner learns before choosing.
    A conflict, not a bad value: deliberately not a ``ValueError``."""


def dependents_fingerprint(dependents: list[DependentConversation]) -> str:
    """What names one set of dependents without listing them: the listing hands it out, and an
    erase given it refuses unless it resolves the very same set, so nobody's conversation is taken
    along that the owner was not shown (ADR 0184)."""
    ids = sorted({dependent.conversation_id for dependent in dependents})
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()


#: The tenant-scoped counterpart: one extension's sweep of everything it holds for a tenant.
TenantEraser = Callable[[WriteView, str], dict[str, int]]


@dataclass(frozen=True)
class RetentionPolicy:
    """Consumer-set TTLs in days, measured from the conversation's last activity.

    ``None`` disables the class — the default for all three: nothing is ever deleted unless the
    consumer asks for it.

    ``journal_idle_days`` is the memory class's finer grain (ADR 0109): instead of deleting the
    agent's memory it prunes the journal rows behind the ``journal_keep_checkpoints``-th newest
    checkpoint — rows no head read folds, kept until now as the rewind/audit trail. The
    conversation stays resumable; what it loses, permanently, is the ability to rewind past the
    checkpoints that survive. K is the dial on that: 1 keeps only the live window, a larger K
    keeps that many restart points at a bounded cost in disk. Set with ``memory_idle_days``, it
    must be the *shorter* of the two — the grain applies while the conversation is still young
    enough to keep its memory, and the class takes over after that.
    """

    replay_ttl_days: int | None = None
    memory_idle_days: int | None = None
    journal_idle_days: int | None = None
    journal_keep_checkpoints: int = 1

    def __post_init__(self) -> None:
        if self.journal_keep_checkpoints < 1:
            raise ValueError(
                f"journal_keep_checkpoints must be at least 1 (the checkpoint reads start at), "
                f"got {self.journal_keep_checkpoints}"
            )
        # A longer idle time is an EARLIER cutoff, so a journal TTL at or above the memory one
        # makes every prune candidate a memory candidate too — and the class delete always wins.
        # The knob would be a policy the operator set, watched report, and never ran.
        if (
            self.journal_idle_days is not None
            and self.memory_idle_days is not None
            and self.journal_idle_days >= self.memory_idle_days
        ):
            raise ValueError(
                f"journal_idle_days ({self.journal_idle_days}) must be shorter than memory_idle_days "
                f"({self.memory_idle_days}): the prune is what happens to a conversation on its way "
                "to losing the whole class, so at or above that age it would never run"
            )

    def enabled(self) -> bool:
        return (
            self.replay_ttl_days is not None or self.memory_idle_days is not None or self.journal_idle_days is not None
        )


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


def _host_tables_in(view) -> bool:
    """Whether this database carries the host module's tables (ADR 0127).

    Retention runs against legacy files too — an instance that predates the host schema, a file a
    tool opened read-only — and neither the capability revocation nor the staged-checkpoint sweep
    may turn an erase into a failure there. Discovery over declaration: what is on disk decides.
    """
    try:
        tables = set(view.tables())
    except Exception:  # pragma: no cover - a backend that cannot enumerate has nothing to sweep
        return False
    return hs.RUNS_BY_CONVERSATION.full in tables and CHECKPOINTS_BY_CONVERSATION.full in tables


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
    txn: WriteView,
    tenant_id: str,
    conversation_id: str,
    row: dict,
    *,
    replay: bool,
    memory: bool,
    removal_reason: str | None = None,
) -> tuple[dict[str, int], list[str]]:
    """Delete the selected content classes inside the caller's write transaction.

    Shared body of retention's ``purge_conversation_data`` and ``erase_conversation`` — the
    caller owns the transaction (and the exclusive writer is the serialisation). Mutates and
    re-writes the conversation ``row`` for the fields that are themselves content (title,
    session pointer) WITHOUT bumping ``updated_at`` — the old SQL's targeted UPDATEs never
    touched it, and a purge must not push an aged-out conversation back up the sidebar.

    ``removal_reason`` stamps ``replay_removed_at``/``replay_removal_reason`` on the row when the
    replay class goes (ADR 0061) — the record saying its own transcript was removed, and why.
    Only the TTL purge passes one: an erasure leaves a gravestone, which says more than a marker
    could, and an eviction has its own body that touches nothing here (the aggregate still holds
    the rows, so nothing was removed in the sense a reader cares about).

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
        "staged_checkpoints": 0,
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
        if removal_reason is not None:
            # Written even when the conversation had nothing to delete: the marker records that a
            # purge reached this conversation, and "no rows were left by then" is not a reason to
            # leave a later reader guessing why the transcript is empty.
            row["replay_removed_at"] = now_utc()
            row["replay_removal_reason"] = removal_reason
            row_dirty = True

    if memory:
        counts["claude_sessions"] = _delete_claude_sessions(
            txn, tenant_id, conversation_id, row.get("provider_session_id")
        )
        counts["memory_journal"] = txn.delete_prefix(MEMORY_JOURNAL, tenant_id, conversation_id)
        # Staged SDK checkpoints are agent memory that has not been committed yet (ADR 0127 §0.8):
        # a run that was mid-turn when this ran holds the conversation's content under its fence,
        # and leaving it would be a purge that spared the newest copy of what it deleted. Host
        # tables, reached through the host-scoped view of this same transaction, so the sweep is
        # atomic with the rest of the class.
        if _host_tables_in(txn):
            counts["staged_checkpoints"] = discard_conversation_in(txn, tenant_id, conversation_id)
        if row.get("provider_session_id") is not None:
            row["provider_session_id"] = None
            row_dirty = True

    if row_dirty:
        _put_conversation(txn, tenant_id, conversation_id, row)
    return counts, refs


def unacknowledged(view: ReadView, tenant_id: str, conversation_id: str) -> bool:
    """Whether any queued outbox envelope still carries rows of this conversation — a ``turn`` or
    ``change`` naming it, or a conversation-less ``change`` whose rows are keyed under it
    (ADR 0033: a write outside a turn may not know its conversation). While this is true the
    aggregate may not hold the conversation complete, and eviction must wait (ADR 0027)."""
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

    One write transaction with the journal off (ADR 0033): the aggregate keeps the record,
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
    prune_journal: int | None = None,
    idle_days: int | None = None,
    local_only: bool = False,
) -> dict[str, int]:
    """Delete the selected data classes of one conversation, atomically.

    ``prune_journal`` is the memory class's finer grain (ADR 0109): keep that many newest
    checkpoints of the memory journal and drop the rows behind them, instead of taking the whole
    class. Ignored when ``memory`` is set — the journal is already gone in that transaction.

    ``local_only`` makes the purge an **eviction** — a purge on an instance whose aggregate keeps
    the record and its own retention (ADR 0033): it delegates to :func:`evict_conversation`,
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
        "staged_checkpoints": 0,
        "memory_journal_pruned": 0,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    if local_only:
        if memory:
            raise ValueError("agent memory cannot be evicted while an aggregate is configured (replay only)")
        if prune_journal is not None:
            raise ValueError("the memory journal cannot be pruned while an aggregate is configured (replay only)")
        if replay:
            counts.update(evict_conversation(db, tenant_id, conversation_id, idle_days=idle_days))
        return counts
    with db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
        row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is None or (idle_days is not None and row["updated_at"] >= now_utc() - timedelta(days=idle_days)):
            counts["skipped_active"] = 1 if idle_days is not None else 0
            return counts
        class_counts, _refs = _erase_content_classes(
            txn, tenant_id, conversation_id, row, replay=replay, memory=memory, removal_reason=REMOVAL_RETENTION
        )
        counts.update(class_counts)
        if prune_journal is not None and not memory:
            counts["memory_journal_pruned"] = prune_superseded(
                txn, tenant_id, conversation_id, keep_checkpoints=prune_journal
            )
    return counts


def find_dependents(
    view: ReadView,
    tenant_id: str,
    conversation_id: str,
    finders: dict[str, DependentsFinder],
    *,
    owned: DependentOwnership | None = None,
    expect: str | None = None,
) -> list[DependentConversation]:
    """The live conversations that ``finders`` derive from ``conversation_id``, owned by its owner.

    Deduplicated in discovery order; the source itself, a dependent that is gone or already
    erased, and one this view cannot see are dropped. ``owned`` decides whose a dependent is
    (by default: the source's ``user_id``, exactly). A dependent of another owner is the
    extension's bug and refuses with :class:`ErasureRefused` — in the listing as in the erase, so
    the owner is told before choosing rather than shown a clean list every erase then refuses, and
    no stranger's title is ever listed. More than :data:`MAX_ERASE_DEPENDENTS` live ones refuses
    alike; the ids a hook names that are
    already gone do not count, so a stale index never blocks an erase. ``expect`` — the
    :func:`dependents_fingerprint` of what the owner was shown — refuses unless the live set is
    that one; a source that is gone resolves nothing and is not checked (its erase is a no-op).

    ``view`` must not be able to write: the hooks are handed it as is, so the erase passes
    ``WriteView.read_only()`` rather than its core-scoped transaction.
    """
    source = view.get(CONVERSATIONS, (tenant_id, conversation_id))
    if source is None or source["status"] == "deleted":
        return []
    named: dict[str, DependentConversation] = {}
    for finder in finders.values():
        for dependent in finder(view, tenant_id, conversation_id):
            named.setdefault(dependent.conversation_id, dependent)
    named.pop(conversation_id, None)
    found: list[DependentConversation] = []
    for dependent in named.values():
        row = view.get(CONVERSATIONS, (tenant_id, dependent.conversation_id))
        if row is None or row["status"] == "deleted":
            continue
        if not (owned(row["user_id"]) if owned is not None else row["user_id"] == source["user_id"]):
            raise ErasureRefused("a dependent conversation belongs to someone else")
        found.append(dependent)
    if len(found) > MAX_ERASE_DEPENDENTS:
        raise ErasureRefused(f"a conversation may have at most {MAX_ERASE_DEPENDENTS} dependents, found {len(found)}")
    if expect is not None and dependents_fingerprint(found) != expect:
        raise ErasureRefused("the derived conversations changed since they were listed")
    return found


def _erase_in(
    txn: WriteView,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str,
    extension_erasers: dict[str, ExtensionEraser] | None,
    replicating: bool,
    dependent_finders: dict[str, DependentsFinder] | None = None,
    dependents_owned: DependentOwnership | None = None,
    dependents_fingerprint: str | None = None,
) -> dict[str, int]:
    """Erase one conversation and, when ``dependent_finders`` is given, the conversations the
    extensions derived from it — all inside the caller's core-scoped write transaction.

    The dependents are discovered here, under the exclusive writer and before the source's own
    hooks remove the indexes they read, so what is erased is exactly what existed at that instant;
    given the listing's ``dependents_fingerprint``, an instant whose set differs from the one the
    owner was shown refuses instead. Depth is one: a dependent's own dependents are not followed.
    The source goes first — its gravestone makes a hook naming it back a no-op — then each
    dependent gets the full erase of its own (and its own ``erase`` command, ADR 0033). The report
    is the source's plus the dependents' per-table sums, ``conversation`` aside;
    ``dependent_conversations`` says how many went.
    """
    dependents = (
        []
        if dependent_finders is None
        else find_dependents(
            txn.read_only(),
            tenant_id,
            conversation_id,
            dependent_finders,
            owned=dependents_owned,
            expect=dependents_fingerprint,
        )
    )
    counts = _erase_one_in(
        txn,
        tenant_id,
        conversation_id,
        usage=usage,
        extension_erasers=extension_erasers,
        replicating=replicating,
    )
    counts["dependent_conversations"] = 0
    for dependent in dependents:
        erased = _erase_one_in(
            txn,
            tenant_id,
            dependent.conversation_id,
            usage=usage,
            extension_erasers=extension_erasers,
            replicating=replicating,
        )
        counts["dependent_conversations"] += erased.pop("conversation")
        for name, count in erased.items():
            counts[name] = counts.get(name, 0) + count
    return counts


def _erase_one_in(
    txn: WriteView,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str,
    extension_erasers: dict[str, ExtensionEraser] | None,
    replicating: bool,
) -> dict[str, int]:
    """The erase body of one conversation, inside the caller's core-scoped write transaction.
    ``replicating`` is whether the database has an aggregate (its outbox writer is installed) —
    without one no ``erase`` command is queued (ADR 0027)."""
    counts = {
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "claude_sessions": 0,
        "memory_journal": 0,
        "staged_checkpoints": 0,
        "revoked_runs": 0,
        "attachment_blobs": 0,
        "turns": 0,
        "llm_calls": 0,
        "conversation": 0,
    }
    # What this erase *keeps*, gathered as it goes and carried by the command so the aggregate
    # ends where the instance did: the gravestone, the scrubbed usage rows, and whatever an
    # extension reports keeping (ADR 0063). Without it the aggregate deletes the whole scope and
    # the two copies quietly disagree — a bug report the instance kept is simply gone there.
    survivors: list[dict] = []
    # Re-read under the exclusive writer (replaces the old FOR UPDATE re-check): a repeated
    # erase, or an id that never existed, is a clean no-op — callers translate to 404.
    row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
    if row is None or row["status"] == "deleted":
        return counts

    # Before anything is deleted: stop honouring the capability of every run still live on this
    # conversation (ADR 0127 §0.8 — "erasure and revocation must invalidate active capabilities so
    # late writes cannot resurrect deleted data"). A run that loaded the conversation before the
    # delete landed is refused at its next operation and at its commit, and the gravestone below
    # closes the same window for the legacy in-process path.
    counts["revoked_runs"] = (
        len(hs.revoke_conversation_in(txn, tenant_id, conversation_id)) if _host_tables_in(txn) else 0
    )

    class_counts, attachment_refs = _erase_content_classes(
        txn, tenant_id, conversation_id, row, replay=True, memory=True
    )
    counts.update(class_counts)

    # Sharing dies with the conversation (ADR 0017) — but core no longer knows how. Grants, the
    # org link and pending invites are the sharing extension's rows now, swept through the same
    # on_erase seam as every other extension's, in this transaction (ADR 0059).
    #
    # Extension-owned conversation data (feedback, bug reports, ...) goes through the on_erase
    # seam: each hook runs inside THIS transaction, scoped to its own table namespace, so an
    # extension's sweep commits (or aborts) atomically with the core erase. This replaces the
    # old ``to_regclass`` table probing.
    for ext_id, eraser in (extension_erasers or {}).items():
        outcome = eraser(txn.scoped(ext_id), tenant_id, conversation_id)
        erased = outcome if isinstance(outcome, Erased) else Erased(counts=outcome or {})
        for name, count in erased.counts.items():
            counts[name] = counts.get(name, 0) + count
        # Scoped on the way out as well: a hook names its own tables, and the command carries
        # them fully qualified so the aggregate puts each back where it came from.
        survivors.extend({**row, "table": f"{ext_id}/{row['table']}"} for row in erased.survivors)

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
            survivors.append(
                {
                    "table": TURNS.full,
                    "key": [tenant_id, tombstone, key[2], key[3]],
                    "value": turn_row,
                }
            )
        counts["turns"] = txn.delete_prefix(TURNS, tenant_id, conversation_id)
        for key, call_row in txn.prefix(LLM_CALLS, tenant_id, conversation_id):
            call_row.update(raw=None, provider_response_id=None, agent_id=None)
            txn.put(LLM_CALLS, (tenant_id, tombstone, key[2], key[3]), call_row)
            survivors.append(
                {
                    "table": LLM_CALLS.full,
                    "key": [tenant_id, tombstone, key[2], key[3]],
                    "value": call_row,
                }
            )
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
    # The link to a parent goes too (ADR 0261): it names another conversation, and the parent's
    # index entry for this child would otherwise offer a gravestone as its dependent.
    if (parent := row.get("parent_conversation_id")) is not None:
        txn.delete(CONVERSATIONS_BY_PARENT, (tenant_id, parent, conversation_id))
    row.update(
        status="deleted", user_id=None, agent_id=None, metadata=None, parent_conversation_id=None, updated_at=now
    )
    txn.delete(CONVERSATIONS_BY_UPDATED, (tenant_id, old_us, conversation_id))
    txn.put(CONVERSATIONS_BY_UPDATED, (tenant_id, to_us(now), conversation_id), {})
    _put_conversation(txn, tenant_id, conversation_id, row)
    counts["conversation"] = 1
    survivors.append({"table": CONVERSATIONS.full, "key": [tenant_id, conversation_id], "value": row})
    # The aggregate erases the scope itself (ADR 0033): nothing above was journaled (the caller
    # opened this transaction with ``replicate=False``), the conversation's queued envelopes go,
    # and one ``erase`` command follows them — carrying what this erase deliberately kept, so the
    # aggregate ends where the instance did rather than a row poorer (ADR 0063).
    enqueue_erase(txn, tenant_id, conversation_id, replicating=replicating, survivors=survivors)
    return counts


def erase_conversation(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str = "tombstone",
    extension_erasers: dict[str, ExtensionEraser] | None = None,
    dependent_finders: dict[str, DependentsFinder] | None = None,
    dependents_owned: DependentOwnership | None = None,
    dependents_fingerprint: str | None = None,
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
      ``agent_id`` and ``actor_user_id`` (names the person who drove the turn)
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

    ``dependent_finders`` (extension id → its ``dependents`` hook) opts this erase into taking the
    conversations the extensions derived from this one along, in the same transaction — the caller
    passes it only when the person chose that (ADR 0184). Omitted, dependents are left alone. A
    dependent of another owner (``dependents_owned``, by default the source's ``user_id``), too
    many of them, or a set whose :func:`dependents_fingerprint` is not the given
    ``dependents_fingerprint`` raises :class:`ErasureRefused` and nothing is erased. The runtime
    always passes the fingerprint of what the owner was shown; this primitive leaves it optional.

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
            dependent_finders=dependent_finders,
            dependents_owned=dependents_owned,
            dependents_fingerprint=dependents_fingerprint,
        )


async def aerase_conversation(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    *,
    usage: str = "tombstone",
    extension_erasers: dict[str, ExtensionEraser] | None = None,
    dependent_finders: dict[str, DependentsFinder] | None = None,
    dependents_owned: DependentOwnership | None = None,
    dependents_fingerprint: str | None = None,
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
            dependent_finders=dependent_finders,
            dependents_owned=dependents_owned,
            dependents_fingerprint=dependents_fingerprint,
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


def _due_by_class(
    db: Database, ttls: dict[str, int | None], tenant_id: str | None
) -> dict[tuple[str, str], dict[str, int]]:
    """The sweep's plan: per conversation, which classes are due for it and under which TTL.

    One scan of one snapshot for every class, where a :func:`_candidates` call per class was a
    full pass over the conversation table each — and three passes that can disagree, a
    conversation touched mid-sweep landing in one class's list but not another's. A class whose
    TTL is ``None`` is off; gravestones are excluded, having no content left to age out.
    """
    active = {name: days for name, days in ttls.items() if days is not None}
    plan: dict[tuple[str, str], dict[str, int]] = {}
    if not active:
        return plan
    cutoffs = {name: now_utc() - timedelta(days=days) for name, days in active.items()}
    with db.read() as view:
        rows = view.prefix(CONVERSATIONS, tenant_id) if tenant_id is not None else view.prefix(CONVERSATIONS)
        for key, row in rows:
            if row["status"] == "deleted":
                continue
            due = {name: active[name] for name, cutoff in cutoffs.items() if row["updated_at"] < cutoff}
            if due:
                plan[(key[0], key[1])] = due
    return plan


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
    acknowledged conversations go (``skipped_unacknowledged`` counts the rest), and a policy that
    touches agent memory at all — ``memory_idle_days`` or ``journal_idle_days`` — is refused. The
    whole class is not evictable (see the module doc), and pruning the journal under an aggregate
    would delete rows the local-first read simply fetches back from it (ADR 0027): a write that
    buys nothing.
    """
    if local_only and policy.memory_idle_days is not None:
        raise ValueError("memory_idle_days cannot be applied as eviction: agent memory stays local")
    if local_only and policy.journal_idle_days is not None:
        raise ValueError(
            "journal_idle_days cannot be applied as eviction: the aggregate still holds the rows "
            "and the local-first read supplements them straight back"
        )
    report = {
        "replay_conversations": 0,
        "memory_conversations": 0,
        "journal_conversations": 0,
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "claude_sessions": 0,
        "memory_journal": 0,
        "memory_journal_pruned": 0,
        # Staged, unpromoted SDK checkpoints go with the conversation they belong to.
        "staged_checkpoints": 0,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    # One plan per conversation: which classes are due for it, and under which TTL each became
    # due. A conversation can be due for more than one, and must then be purged in ONE
    # transaction rather than once per class.
    plan = _due_by_class(
        db,
        {
            "replay": policy.replay_ttl_days,
            "memory": policy.memory_idle_days,
            "journal": policy.journal_idle_days,
        },
        tenant_id,
    )
    # Counted as what the sweep will actually do, not as what a TTL matched: a conversation due
    # for the memory class loses the whole journal, so its prune never runs and reporting it as
    # one would read as "pruned, nothing to remove" to the operator checking the policy works.
    report["replay_conversations"] = sum(1 for due in plan.values() if "replay" in due)
    report["memory_conversations"] = sum(1 for due in plan.values() if "memory" in due)
    report["journal_conversations"] = sum(1 for due in plan.values() if "journal" in due and "memory" not in due)
    if dry_run:
        return report

    # Re-check age inside each conversation's write transaction (idle_days): a turn landing
    # between the scan above and the transaction bumps updated_at to now, which fails any
    # positive TTL — the smallest applicable TTL is therefore an exact raced-back-to-active
    # detector.
    for key, due in sorted(plan.items()):
        counts = purge_conversation_data(
            db,
            *key,
            replay="replay" in due,
            memory="memory" in due,
            prune_journal=policy.journal_keep_checkpoints if "journal" in due else None,
            idle_days=min(due.values()),
            local_only=local_only,
        )
        for table, n in counts.items():
            report[table] += n
    return report


def delete_tenant(
    db: Database, tenant_id: str, *, extension_erasers: dict[str, TenantEraser] | None = None
) -> dict[str, int]:
    """Remove every core row of one tenant — the GDPR-style tenant deletion (and the test
    suite's cleanup primitive). ONE unrestricted write transaction.

    Core tables only, plus whatever each installed extension sweeps through its own
    ``on_tenant_erase`` hook (step 7 / ADR 0059): this function must not need to know which
    extensions exist, or what their tables are called. Returns ``{table: deleted_count}``.

    Replication-wise this is one ``erase`` of the tenant (ADR 0033): the body is not
    journaled, the tenant's queued envelopes are dropped, and the aggregate sweeps its own copy.
    """
    counts: dict[str, int] = {}
    # Unrestricted: tenant erasure is infrastructure, like schema DDL.
    with db.write_sync(replicate=False) as txn:
        for table in TENANT_KEYED:
            counts[table.name] = txn.delete_prefix(table, tenant_id)
        # Extension-owned tenant data, through the same seam shape as the conversation erase and
        # inside this one transaction: an extension's sweep commits, or aborts, with core's. An
        # extension that declares no hook is simply not swept — stated in Extension.on_tenant_erase,
        # not silently assumed here.
        for ext_id, eraser in (extension_erasers or {}).items():
            for name, count in (eraser(txn.scoped(ext_id), tenant_id) or {}).items():
                counts[name] = counts.get(name, 0) + count
        enqueue_erase(txn, tenant_id, replicating=db.outbox_writer is not None)
    return counts
