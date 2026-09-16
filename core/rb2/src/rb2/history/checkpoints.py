"""Staged SDK checkpoint rows — the storage half of the fenced checkpoint lifecycle (ADR 0127 §0.8).

A *checkpoint* is SDK state a runtime writes **while a turn is still running**: the Claude Agent
SDK mirrors every transcript entry as it is produced (~100ms cadence), and a long journalled run
may park the memory it has built so far. Before ADR 0127 those writes went straight into the
durable stores from inside the runtime, in their own small transactions, which is exactly why the
in-process runtime still carries a compensating cleanup for a turn it ends up dropping: the rows
were already there, justified by a turn that never landed.

Here they are **staged** instead. Every row lives under its run's ``(run_id, generation)`` fence
and nowhere else:

* a history reader never sees one — these are host tables, not ``core`` tables, and no console
  read, no ``history`` page and no ``memory`` fold touches them;
* a *successor* runtime never sees one either, and not because a check refuses it: the fence is
  the first two key columns, so there is no key a replaced generation could name to reach the
  rows of the generation it replaced;
* a promotion is the only way a staged row becomes durable state, and
  :mod:`rb2.host.checkpoints` runs it inside the turn's own write transaction, so a turn's
  history and its promoted checkpoints land together or not at all.

This module is the raw storage: staging with per-fence dedup, ordered reads, and the two sweeps
(one fence, one conversation). **It decides nothing** — which kinds exist, what a commit promotes
and what a cancelled, failed or abandoned run leaves behind are policy, and policy lives in
:mod:`rb2.host.checkpoints` where the capability and the commit pipeline are. Retention imports
this module and not that one, because :mod:`rb2.history` is the lower layer.

Ordering is the invariant to protect. ``seq`` is allocated last-key+1 inside the caller's write
transaction, under the same exclusive writer that serialises every other allocation in this
repo, and is global to the fence rather than per subkey — so the interleaving of a session's
main transcript and its subagent files survives staging exactly as the SDK produced it, and a
promotion that replays the rows in ``seq`` order replays the run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from rb2.db import ReadView, WriteView

from .host_schema import CHECKPOINTS, CHECKPOINTS_BY_CONVERSATION, CHECKPOINTS_BY_UUID, host_scoped, now_utc


@dataclass(frozen=True)
class StagedEntry:
    """One staged checkpoint row.

    ``kind`` names the adapter family that wrote it (:mod:`rb2.host.checkpoints` owns the
    vocabulary). ``subkey`` is the append stream the entry belongs to *within* that kind — the
    Claude SDK's ``(session_id, project_key, subpath)`` rendered to one string — and is what
    ``entry_uuid`` dedup is scoped by, so two sessions re-sending the same uuid do not silently
    collapse into one row. ``key`` is the structured form of the same thing, kept because a
    promotion has to address the durable store by it.
    """

    kind: str
    subkey: str
    key: dict[str, Any]
    entry: dict | None = None
    payload: bytes | None = None
    entry_uuid: str | None = None
    meta: dict = field(default_factory=dict)
    seq: int | None = None
    staged_at: datetime | None = None

    def as_row(self, tenant: str, conversation_id: str, staged_at: datetime) -> dict:
        return {
            "kind": self.kind,
            "subkey": self.subkey,
            "key": dict(self.key),
            "entry": self.entry,
            "payload": self.payload,
            "entry_uuid": self.entry_uuid,
            "meta": dict(self.meta),
            "tenant": tenant,
            "conversation_id": conversation_id,
            "staged_at": staged_at,
        }

    @classmethod
    def from_row(cls, seq: int, row: dict) -> StagedEntry:
        payload = row.get("payload")
        return cls(
            kind=row["kind"],
            subkey=row["subkey"],
            key=dict(row.get("key") or {}),
            entry=row.get("entry"),
            payload=None if payload is None else bytes(payload),
            entry_uuid=row.get("entry_uuid"),
            meta=dict(row.get("meta") or {}),
            seq=seq,
            staged_at=row.get("staged_at"),
        )


def stage_in(
    txn: WriteView,
    *,
    run_id: str,
    generation: int,
    tenant: str,
    conversation_id: str,
    entries: list[StagedEntry],
    staged_at: datetime | None = None,
) -> int:
    """Append ``entries`` under the fence; returns how many rows were actually written.

    Deduplication is by ``(fence, subkey, entry_uuid)`` and mirrors what
    :func:`rb2.core.session_store.append_session_entries_in` does for the durable table: the SDK
    re-sends entries it has already handed over, and the *first* copy is the one kept. An entry
    with no uuid is always appended — the adapters that carry no per-entry identity (the journal
    chunks) rely on the caller not repeating itself, exactly as the durable journal does.
    """
    host = host_scoped(txn)
    at = staged_at or now_utc()
    last = host.last(CHECKPOINTS, run_id, generation)
    seq = (last[0][2] + 1) if last is not None else 0
    written = 0
    for entry in entries:
        if entry.entry_uuid is not None:
            uuid_key = (run_id, generation, entry.subkey, entry.entry_uuid)
            if host.get(CHECKPOINTS_BY_UUID, uuid_key) is not None:
                continue  # the runtime re-sent an entry; keep the first copy
            host.put(CHECKPOINTS_BY_UUID, uuid_key, {})
        host.put(CHECKPOINTS, (run_id, generation, seq), entry.as_row(tenant, conversation_id, at))
        seq += 1
        written += 1
    if written:
        host.put(CHECKPOINTS_BY_CONVERSATION, (tenant, conversation_id, run_id, generation), {"staged_at": at})
    return written


def staged_in(
    view: ReadView, run_id: str, generation: int, *, kind: str | None = None, subkey: str | None = None
) -> list[StagedEntry]:
    """Every staged row of the fence in ``seq`` order, optionally narrowed to one kind or stream.

    Narrowing is a filter over the fence's rows rather than an index: a fence holds one turn's
    mid-run appends, which is the bound that makes the scan the right shape. An index per subkey
    would buy nothing and would have to be kept correct through promotion and both sweeps.
    """
    rows = view.prefix(CHECKPOINTS, run_id, generation)
    out = [StagedEntry.from_row(key[2], row) for key, row in rows]
    if kind is not None:
        out = [e for e in out if e.kind == kind]
    if subkey is not None:
        out = [e for e in out if e.subkey == subkey]
    return out


def staged_subkeys_in(view: ReadView, run_id: str, generation: int, *, kind: str | None = None) -> list[str]:
    """The distinct append streams the fence holds, sorted — the staged half of
    ``SessionStore.list_subkeys``."""
    return sorted({e.subkey for e in staged_in(view, run_id, generation, kind=kind)})


def staged_count_in(view: ReadView, run_id: str, generation: int) -> int:
    return len(view.prefix(CHECKPOINTS, run_id, generation))


def discard_in(txn: WriteView, run_id: str, generation: int, *, tenant: str, conversation_id: str) -> int:
    """Drop the fence's staged rows and its index entries; returns the count.

    The one way a staged row leaves without becoming durable state. Called by the commit
    transaction for a kind whose policy discards, by the cleanup of a cancelled, refused or
    abandoned run, and by erasure.
    """
    host = host_scoped(txn)
    removed = host.delete_prefix(CHECKPOINTS, run_id, generation)
    host.delete_prefix(CHECKPOINTS_BY_UUID, run_id, generation)
    host.delete(CHECKPOINTS_BY_CONVERSATION, (tenant, conversation_id, run_id, generation))
    return removed


def discard_entries_in(txn: WriteView, run_id: str, generation: int, seqs: list[int]) -> int:
    """Drop named rows of a fence — what a promotion of *one* kind leaves behind when another
    kind's rows are still staged. Keys only: nothing decodes the payloads being thrown away."""
    host = host_scoped(txn)
    return sum(host.delete(CHECKPOINTS, (run_id, generation, seq)) for seq in seqs)


def forget_fence_in(txn: WriteView, run_id: str, generation: int, *, tenant: str, conversation_id: str) -> None:
    """Drop the fence's index rows once its staged rows are gone. Safe to call on an empty fence:
    the dedup index is what keeps a promoted uuid from being re-staged by a late retry, so it goes
    only when the fence itself is finished with."""
    host = host_scoped(txn)
    host.delete_prefix(CHECKPOINTS_BY_UUID, run_id, generation)
    host.delete(CHECKPOINTS_BY_CONVERSATION, (tenant, conversation_id, run_id, generation))


def fences_of_conversation_in(view: ReadView, tenant: str, conversation_id: str) -> list[tuple[str, int]]:
    """``(run_id, generation)`` of every fence holding staged rows for the conversation."""
    return [(key[2], key[3]) for key, _ in view.prefix(CHECKPOINTS_BY_CONVERSATION, tenant, conversation_id)]


def all_fences_in(view: ReadView) -> list[tuple[str, str, str, int, datetime | None]]:
    """``(tenant, conversation_id, run_id, generation, staged_at)`` for every fence that holds
    staged rows — the cleanup sweep's enumeration.

    Over the index, never over :data:`CHECKPOINTS` itself: the index holds one small row per
    fence, so a sweep across a whole deployment decodes no payload at all.
    """
    return [
        (key[0], key[1], key[2], key[3], row.get("staged_at")) for key, row in view.prefix(CHECKPOINTS_BY_CONVERSATION)
    ]


def discard_conversation_in(txn: WriteView, tenant: str, conversation_id: str) -> int:
    """Drop every staged row of every one of the conversation's fences — erasure's hook.

    Erasure covers staged checkpoints (ADR 0127 §4): a run that was mid-turn when the
    conversation was deleted holds the deleted conversation's content in its fence, and leaving
    it would mean an erase that did not erase.
    """
    removed = 0
    for run_id, generation in fences_of_conversation_in(txn, tenant, conversation_id):
        removed += discard_in(txn, run_id, generation, tenant=tenant, conversation_id=conversation_id)
    return removed
