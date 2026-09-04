"""The replication outbox: every committed write's envelope, written in the write's own transaction.

ADR 0027 makes the turn the replication unit and puts a ``core/replication_outbox`` row inside
``HistoryStore.turn()``'s single write transaction, so a committed turn and its queue entry exist
together or not at all. ADR 0033 extends that to every write: once :func:`install` has run,
``rb2.db.Database.write_sync`` hands each transaction's :class:`rb2.db.ChangeJournal` — every
write to a **replicating** table (ADR 0031 — every primary table of every module, the
declaration says which), including the writes an extension's ``in_commit`` hook makes under its
own namespace — to :func:`outbox_writer`, which puts the envelope(s) before the commit. No call
site enqueues by hand.

The row value is the **envelope** of ADR 0031 minus the lease generation — that belongs to
the drain, which stamps the generation it holds at ship time, not to the commit:

``{turn_id, kind, tenant, conversation_id, rows: [{table, key, value}], blob_refs, created_at}``

- ``kind`` is one of :data:`KINDS` (ADR 0033): ``turn`` — the one transaction of
  ``HistoryStore.turn()``, lease-checked by the aggregate; ``change`` — the rows one other
  transaction wrote, ``conversation_id`` carried when the writer knew it but never checked
  against the lease; ``erase`` — no rows, a command the aggregate executes over the scope
  ``(tenant, conversation_id?)``. A row without ``kind`` (written before 0038) reads as ``turn``.
- ``turn_id`` is a fresh UUID; the aggregate is idempotent on it (delivery is at-least-once).
- ``rows`` are in write order; ``value`` is ``None`` for a delete. A key written twice in one
  transaction appears twice — the aggregate applies them in order and the last write wins, as it
  did locally. A change that touched two tenants is split into one envelope per tenant, the
  tenant read off each row (:func:`tenant_of`: key ``tenant``/``tenant_id``, else value, else the
  context's).
- ``blob_refs`` are the blobs whose bytes the drain must have uploaded before the envelope ships
  (ADR 0031): every ``core/blobs`` row the turn stored, and every ``core/conversation_blobs``
  *link* it recorded. A mere mention is not listed — it may name bytes no one ever stored, and the
  launcher acknowledges a turn only once every listed ref is present (``blobs_missing`` otherwise),
  so a ref that can never be uploaded would hold the turn forever. A deleted ``core/blobs`` row is
  not listed either; the launcher drops the bytes when it applies the delete.
- A ``core/blobs`` row travels as **metadata only**: ``data`` is stripped from its value. The bytes
  go up the blob route ahead of the envelope (:func:`strip_blob_bytes`).

The outbox ``id`` is strictly increasing across the life of the file — ``max(last + 1,
now_us)`` under the exclusive writer — so a drain reading from the head ships envelopes in commit
order and per-conversation order follows (ADR 0030); it never restarts after the table
empties. The drain side (:func:`pending`, :func:`acknowledge`, :func:`depth`) is what the
background task of ADR 0030 consumes.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Mapping
from datetime import datetime

from rb2.db import ChangeJournal, Context, Database, ReadView, TableSpec, WriteView

from .tables import BLOBS, CONVERSATION_BLOBS, REPLICATION_OUTBOX, now_utc, to_us

#: The most turns one drain request carries (ADR 0030).
DRAIN_BATCH_SIZE = 100

#: The envelope kinds of ADR 0033.
KINDS = ("turn", "change", "erase")

_TENANT_COLUMNS = ("tenant", "tenant_id")


def install(db: Database) -> None:
    """Make ``db`` write an outbox row for every journaled transaction (ADR 0033). Called
    once at boot, after the schemas are applied."""
    db.outbox_writer = functools.partial(outbox_writer, specs=db.specs)


def tenant_of(spec: TableSpec | None, key: tuple, value: dict | None, default: str | None) -> str | None:
    """The tenant a journaled row belongs to, as ADR 0032's backfill reads it: a
    ``tenant``/``tenant_id`` key column, else the same field in the value, else ``default`` —
    the writer's own context, or ``None`` for a row that is global (an ``auth/users`` row)."""
    if spec is not None:
        names = spec.key_names
        for column in _TENANT_COLUMNS:
            if column in names:
                return key[names.index(column)]
    if value:
        for column in _TENANT_COLUMNS:
            if value.get(column) is not None:
                return str(value[column])
    return default


def _next_id(txn: WriteView) -> int:
    last = txn.last(REPLICATION_OUTBOX)
    floor = (last[0][0] + 1) if last is not None else 0
    return max(floor, to_us(now_utc()))


def outbox_writer(
    txn: WriteView, journal: ChangeJournal, context: Context, *, specs: Mapping[str, TableSpec] | None = None
) -> None:
    """The :attr:`rb2.db.Database.outbox_writer`: the transaction's envelope(s) from what its
    ``journal`` recorded, as the LAST write of the transaction so every replicating row is in it.

    A ``turn`` is one envelope under the context's tenant and conversation. A ``change`` is one
    envelope per tenant its rows touched — almost always one — each carrying the context's
    ``conversation_id`` (informational, ADR 0033). ``specs`` (the database's, bound by
    :func:`install`) is how a journaled key is read by column name.
    """
    if context.kind == "turn":
        rows, blob_refs = _wire_rows(journal.changes)
        enqueue_envelope(
            txn,
            turn_id=uuid.uuid4().hex,
            kind="turn",
            tenant=context.tenant,
            conversation_id=context.conversation_id,
            rows=rows,
            blob_refs=blob_refs,
        )
        return
    by_tenant: dict[str | None, list[tuple[str, tuple, dict | None]]] = {}
    for table, key, value in journal.changes:
        spec = specs.get(table) if specs else None
        by_tenant.setdefault(tenant_of(spec, key, value, context.tenant), []).append((table, key, value))
    for tenant, changes in by_tenant.items():
        rows, blob_refs = _wire_rows(changes)
        enqueue_envelope(
            txn,
            turn_id=uuid.uuid4().hex,
            kind="change",
            tenant=tenant,
            conversation_id=context.conversation_id,
            rows=rows,
            blob_refs=blob_refs,
        )


def _wire_rows(changes: list[tuple[str, tuple, dict | None]]) -> tuple[list[dict], list[str]]:
    blob_refs: set[str] = set()
    rows = []
    for table, key, value in changes:
        if table == BLOBS.full and value is not None:
            value = strip_blob_bytes(value)
            blob_refs.add(key[1])
        elif table == CONVERSATION_BLOBS.full and value is not None and value.get("link"):
            blob_refs.add(key[2])
        rows.append({"table": table, "key": list(key), "value": value})
    return rows, sorted(blob_refs)


def enqueue_erase(
    txn: WriteView,
    tenant: str,
    conversation_id: str | None = None,
    *,
    replicating: bool = True,
    survivors: list[dict] | None = None,
) -> int | None:
    """Queue the ``erase`` command for a scope — one tenant, or one conversation of it — after
    **deleting the scope's pending outbox rows**, so nothing of the scope ships after the erase
    (ADR 0033). Call from the erasing transaction, which itself runs ``replicate=False``.

    ``survivors`` are the rows the erase deliberately kept — the gravestone, the scrubbed usage
    rows, an extension's retained records — carried so the aggregate applies them *after* clearing
    the scope and ends in the state the instance is in (ADR 0063). Without them the aggregate's
    blanket scope delete leaves the two copies disagreeing about every row an erase keeps.

    ``replicating`` is whether this instance has an aggregate (``db.outbox_writer`` installed).
    Without one nothing is queued (ADR 0027) — unless the scope still had rows queued from
    when it did, in which case the erase follows them so a returning aggregate never keeps what
    was erased. Returns the command's outbox id, or ``None`` when none was queued."""
    dropped = 0
    for key, row in txn.prefix(REPLICATION_OUTBOX):
        if row.get("tenant") != tenant:
            continue
        if conversation_id is not None and row.get("conversation_id") != conversation_id:
            continue
        txn.delete(REPLICATION_OUTBOX, key)
        dropped += 1
    if not replicating and dropped == 0:
        return None
    return enqueue_envelope(
        txn,
        turn_id=uuid.uuid4().hex,
        kind="erase",
        tenant=tenant,
        conversation_id=conversation_id,
        rows=list(survivors or []),
        blob_refs=[],
    )


def enqueue_envelope(
    txn: WriteView,
    *,
    turn_id: str,
    tenant: str | None,
    conversation_id: str | None,
    rows: list[dict],
    blob_refs: list[str],
    kind: str = "turn",
) -> int:
    """Queue one ready-made envelope (a backfill's, ADR 0032 — ``conversation_id`` ``None``
    for a conversation-less one); :func:`outbox_writer` is the live path onto this."""
    if kind not in KINDS:
        raise ValueError(f"envelope kind must be one of {KINDS}, got {kind!r}")
    row_id = _next_id(txn)
    txn.put(
        REPLICATION_OUTBOX,
        (row_id,),
        {
            "turn_id": turn_id,
            "kind": kind,
            "tenant": tenant,
            "conversation_id": conversation_id,
            "rows": rows,
            "blob_refs": list(blob_refs),
            "created_at": now_utc(),
        },
    )
    return row_id


def strip_blob_bytes(row: dict) -> dict:
    """The ``core/blobs`` row as it replicates: everything but ``data`` (ADR 0031 — the bytes
    do not ride in a row). ``storage`` says where they went so a reader of the aggregate's copy
    knows to fetch them from the launcher's blob route rather than look for ``data``."""
    value = {k: v for k, v in row.items() if k != "data"}
    value["storage"] = "aggregate"
    return value


def pending(view: ReadView, limit: int = DRAIN_BATCH_SIZE) -> list[tuple[int, dict]]:
    """The oldest ``limit`` queued turns, in commit order: ``[(outbox_id, envelope), ...]``."""
    return [(key[0], row) for key, row in view.prefix(REPLICATION_OUTBOX, limit=limit)]


def acknowledge(txn: WriteView, outbox_ids: list[int]) -> int:
    """Drop acknowledged turns from the queue; returns how many rows were actually removed."""
    return sum(1 for i in outbox_ids if txn.delete(REPLICATION_OUTBOX, (i,)))


def depth(view: ReadView) -> tuple[int, datetime | None]:
    """``(queued turns, created_at of the oldest)`` — what ADR 0030 asks operators be shown."""
    head = view.prefix(REPLICATION_OUTBOX, limit=1)
    return view.count(REPLICATION_OUTBOX), (head[0][1]["created_at"] if head else None)
