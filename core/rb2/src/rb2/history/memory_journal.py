"""The memory journal — THE persistence shape for snapshot-shaped SDKs' agent memory.

Where ``claude_sessions`` mirrors a journal the Claude SDK authors itself (its keys, its entries,
written mid-run in their own small transactions), this journal is authored by *us*: a snapshot
SDK hands back the whole history after the run, the turn's delta is cut out (``journal_delta`` —
by the adapter when it drives the run, by the serve layer for ``app.agent`` functions), and the
app appends it inside the same ``_persist_turn`` write transaction as everything else — which is
why the write methods take the open ``WriteView`` explicitly (``txn=``) and need no locking of
their own (the exclusive writer serialises seq allocation). There is no blob fallback: the
journal is a conversation's only agent-memory source.

Every payload is one serialized JSON array chunk in the conversation's SDK wire format (OpenAI
input items / Pydantic AI messages — a conversation is pinned to one SDK, so its journal is
homogeneous). Materialisation never interprets beyond that: decrypt each payload, parse each as a
JSON array, concatenate, re-encode. ``kind='checkpoint'`` rows carry the full history up to their
seq; reads start at the newest checkpoint, but earlier rows are deliberately kept — they are the
rewind/audit trail (``materialize(up_to_seq=...)`` reaches past a checkpoint), pruned only by
retention/erasure. ``prune_superseded`` below is retention's intra-conversation grain: it drops
the rows behind the K-th newest checkpoint, which shortens that rewind trail permanently — the
whole trade-off of the knob.

The cipher seam is the E2EE-readiness surface: payloads are opaque bytes, so at-rest encryption
with per-conversation keys plugs in as a ``PayloadCipher`` without touching the schema or this
store's logic. (True client-held-key E2EE is out of reach for agent memory regardless — the
server must hand the model plaintext during every run.)
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Protocol

from rb2.db import Context, Database, ReadView, WriteView

from .local_first import supplemented_prefix
from .tables import CORE, MEMORY_JOURNAL, now_utc


class MemoryFormatMismatch(ValueError):
    """The selected adapter cannot continue this conversation's native memory."""


def journal_delta(prior: list, full: list) -> tuple[str, bytes]:
    """The turn's journal write for the memory state ``full`` given the loaded ``prior`` state.

    ``("entry", delta-json)`` when ``prior`` is an exact structural prefix of ``full`` — the
    normal append-only turn, only the new items land in the journal. ``("checkpoint", full-json)``
    when the prefix diverged — history was rewritten (compaction, a handoff input filter, an
    ``app.agent`` function that edits what it was handed) and the old rows no longer prefix this
    state, so the full state is stored and reads restart from it. The fallback makes the journal
    correct for ANY producer; only its write amplification varies with how append-only the
    producer is.
    """
    if full[: len(prior)] == prior:
        return "entry", json.dumps(full[len(prior) :]).encode()
    return "checkpoint", json.dumps(full).encode()


def fold_chunks(chunks: Iterable[bytes]) -> bytes:
    """Concatenate serialized JSON-array chunks into one array, the way a journal read folds rows.

    Extracted from :meth:`MemoryJournalStore._fold` because the same fold is owed to chunks that
    are *not* journal rows: a run's staged journal checkpoints are the same
    wire-format arrays, and a resume of that run reads its committed journal and its staged tail
    as one history. Doing it here keeps "a conversation's memory is the concatenation of its
    chunks, uninterpreted beyond that" one statement rather than two that could drift.
    """
    items: list = []
    for chunk in chunks:
        items.extend(json.loads(chunk))
    return json.dumps(items).encode()


def _kth_newest_checkpoint(view: ReadView, tenant_id: str, conversation_id: str, k: int) -> int | None:
    """The seq of the ``k``-th newest checkpoint row, or ``None`` when the journal holds fewer.

    Read from the tail in a doubling window rather than by scanning the conversation whole,
    because ``prefix`` decodes every row it returns — payloads included — and the journals this
    exists for are the ones where that is hundreds of megabytes inside the exclusive writer. A
    checkpoint-per-turn journal, the pathological case, answers from the first window. The window
    is the wrong shape only for a journal that is one old checkpoint behind thousands of entries,
    which is also the journal whose rows are small deltas and whose prune frees almost nothing.
    """
    window = max(k * 4, 16)
    while True:
        rows = view.prefix(MEMORY_JOURNAL, tenant_id, conversation_id, reverse=True, limit=window)
        seen = 0
        for key, row in rows:
            if row["kind"] == "checkpoint":
                seen += 1
                if seen == k:
                    return key[2]
        if len(rows) < window:  # the whole journal fit in the window and holds fewer than k
            return None
        window *= 2


def prune_superseded(txn: WriteView, tenant_id: str, conversation_id: str, *, keep_checkpoints: int = 1) -> int:
    """Delete the rows behind the ``keep_checkpoints``-th newest checkpoint; returns the count.

    Retention's intra-conversation grain, the counterpart of
    :meth:`MemoryJournalStore.delete_conversation`'s whole-journal wipe. ``keep_checkpoints=1``
    keeps exactly the rows a head read folds; a larger K keeps that many restart points, so a
    rewind can still reach the state before the last K-1 compactions. Nothing at or after the kept
    checkpoint is touched — the head in particular, which is where ``_append`` allocates the next
    seq from, so pruning never disturbs numbering.

    A free function rather than a store method: finding a checkpoint reads ``kind``, which is
    plaintext by design, so this needs neither the cipher nor the database — only the caller's
    open transaction, which is also the rule that keeps it callable from inside ``purge``'s
    per-conversation write (never open a nested one).

    Returns ``0`` when the journal holds fewer than K checkpoints — nothing is superseded yet.
    """
    if keep_checkpoints < 1:
        raise ValueError(f"keep_checkpoints must be at least 1, got {keep_checkpoints}")
    cut_seq = _kth_newest_checkpoint(txn, tenant_id, conversation_id, keep_checkpoints)
    if cut_seq is None:
        return 0
    oldest = txn.prefix(MEMORY_JOURNAL, tenant_id, conversation_id, limit=1)
    if not oldest:
        return 0
    # Delete by key over the seq range, never by reading the rows first: `delete` packs a key and
    # touches no value, so pruning a journal of fat checkpoints never decodes the payloads it is
    # throwing away. Per-key rather than `delete_prefix` because this is a range in the MIDDLE of
    # the conversation's prefix, and only a per-key delete names each removed row on the
    # replication envelope. A seq the range does not cover is a no-op that returns
    # False, so the count stays exact even if the run is not contiguous.
    return sum(txn.delete(MEMORY_JOURNAL, (tenant_id, conversation_id, seq)) for seq in range(oldest[0][0][2], cut_seq))


class PayloadCipher(Protocol):
    """At-rest encryption seam for journal payloads. Implementations derive the key from the
    (tenant, conversation) scope; the store never sees key material."""

    def encrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes: ...

    def decrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes: ...


class NoopCipher:
    """The default: payloads stored as-is."""

    def encrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes:
        return data

    def decrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes:
        return data


class MemoryJournalStore:
    """Append/materialize over ``core/memory_journal``. Pass the open turn transaction as
    ``txn=`` from the persist path — the last-key+1 allocation is only safe inside a write
    transaction (redb's exclusive writer is the serialisation)."""

    def __init__(self, db: Database, cipher: PayloadCipher | None = None) -> None:
        self.db = db
        self.cipher = cipher or NoopCipher()

    @contextmanager
    def _view(self, txn: WriteView | None):
        if txn is not None:
            yield txn
        else:
            with self.db.read() as view:
                yield view

    @staticmethod
    def _head(view: ReadView, tenant_id: str, conversation_id: str) -> int | None:
        last = view.last(MEMORY_JOURNAL, tenant_id, conversation_id)
        return last[0][2] if last is not None else None

    def head_seq(self, tenant_id: str, conversation_id: str, *, txn: WriteView | None = None) -> int | None:
        """The newest seq, or ``None`` for an empty journal — the adapter-load records this as
        ``ctx.journal_base_seq`` and the persist re-checks it inside the turn transaction."""
        with self._view(txn) as view:
            return self._head(view, tenant_id, conversation_id)

    def append_entry(
        self,
        tenant_id: str,
        conversation_id: str,
        payload: bytes,
        sdk: str | None = None,
        sdk_version: str | None = None,
        *,
        txn: WriteView | None = None,
    ) -> int:
        return self._append(tenant_id, conversation_id, "entry", payload, sdk, sdk_version, txn)

    def append_checkpoint(
        self,
        tenant_id: str,
        conversation_id: str,
        payload: bytes,
        sdk: str | None = None,
        sdk_version: str | None = None,
        *,
        txn: WriteView | None = None,
    ) -> int:
        return self._append(tenant_id, conversation_id, "checkpoint", payload, sdk, sdk_version, txn)

    def _append(
        self,
        tenant_id: str,
        conversation_id: str,
        kind: str,
        payload: bytes,
        sdk: str | None,
        sdk_version: str | None,
        txn: WriteView | None,
    ) -> int:
        sealed = self.cipher.encrypt(bytes(payload), tenant_id=tenant_id, conversation_id=conversation_id)

        def write(view: WriteView) -> int:
            head = self._head(view, tenant_id, conversation_id)
            seq = 0 if head is None else head + 1
            view.put(
                MEMORY_JOURNAL,
                (tenant_id, conversation_id, seq),
                {
                    "kind": kind,
                    "sdk": sdk,
                    "sdk_version": sdk_version,
                    "payload": sealed,
                    "created_at": now_utc(),
                },
            )
            return seq

        if txn is not None:
            return write(txn)
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as view:
            return write(view)

    def materialize(
        self, tenant_id: str, conversation_id: str, up_to_seq: int | None = None
    ) -> tuple[bytes, int] | None:
        """The full memory bytes assembled from the journal, plus the head seq that was read.

        Starts at the newest checkpoint at-or-before ``up_to_seq`` (the whole journal when
        ``None``) and concatenates every JSON array chunk after it. ``up_to_seq`` is the rewind
        seam: an earlier seq reproduces the memory as it stood then. ``None`` when the journal has
        no rows in range — the caller falls back to a fresh start.
        """
        with self.db.read() as view:
            rows = view.prefix(MEMORY_JOURNAL, tenant_id, conversation_id)
        return self._fold(rows, tenant_id, conversation_id, up_to_seq)

    def _fold(
        self,
        rows: list[tuple[tuple, dict]],
        tenant_id: str,
        conversation_id: str,
        up_to_seq: int | None,
        expected_sdk: str | None = None,
    ) -> tuple[bytes, int] | None:
        if up_to_seq is not None:
            rows = [(key, row) for key, row in rows if key[2] <= up_to_seq]
        if not rows:
            return None
        start = 0
        for i in range(len(rows) - 1, -1, -1):
            if rows[i][1]["kind"] == "checkpoint":
                start = i
                break
        # Only the active chain must be compatible. Legacy unstamped entries
        # have no reliable format identifier, so leave those to the adapter.
        if expected_sdk and any(row.get("sdk") not in (None, expected_sdk) for _, row in rows[start:]):
            raise MemoryFormatMismatch
        chunks = [
            self.cipher.decrypt(bytes(row["payload"]), tenant_id=tenant_id, conversation_id=conversation_id)
            for _, row in rows[start:]
        ]
        return fold_chunks(chunks), rows[-1][0][2]

    async def has_memory(self, tenant_id: str, conversation_id: str) -> bool:
        """Check for a journal before starting a native session on an existing conversation."""
        return bool(await supplemented_prefix(self.db, MEMORY_JOURNAL, tenant_id, conversation_id))

    async def amaterialize(
        self, tenant_id: str, conversation_id: str, up_to_seq: int | None = None, *, expected_sdk: str | None = None
    ) -> tuple[bytes, int] | None:
        """Async ``materialize`` for the serving layer — local-first, supplemented from the
        aggregate: after a lease handover the journal's earlier rows live only
        there, and without them the agent would start the conversation with no memory. The write
        methods stay sync-only: they run inside ``_persist_turn``'s worker thread, which owns the
        turn transaction."""
        rows = await supplemented_prefix(self.db, MEMORY_JOURNAL, tenant_id, conversation_id)
        return self._fold(rows, tenant_id, conversation_id, up_to_seq, expected_sdk)

    def delete_conversation(self, tenant_id: str, conversation_id: str, *, txn: WriteView | None = None) -> int:
        """Wipe the conversation's journal — the erasure/retention hook.

        Given a ``txn`` the caller owns the scope (erasure and retention run theirs unjournaled).
        Opening its own, this names the scope like every other writer: the journal reads
        the tenant off the key but never the conversation, and an unnamed one leaves the deletes'
        envelope behind when that conversation is erased.
        """
        if txn is not None:
            return txn.delete_prefix(MEMORY_JOURNAL, tenant_id, conversation_id)
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as view:
            return view.delete_prefix(MEMORY_JOURNAL, tenant_id, conversation_id)
