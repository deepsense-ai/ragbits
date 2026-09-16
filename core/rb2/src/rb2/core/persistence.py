"""Application policy for logical turn content before the durable transaction."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from rb2.db import WriteView

from rb2.history.memory_journal import MemoryJournalStore, journal_delta

from .adapter import AdapterCut, MemoryOutcome, NoMemory, Rewritten, SelfManaged
from .events import assistant_text_from_events

if TYPE_CHECKING:
    from .adapter import TurnContext

logger = logging.getLogger("ragbits.persistence")


class PersistencePolicyError(RuntimeError):
    """Content preparation refused persistence, without exposing content in errors."""


@dataclass
class TurnRecord:
    """Content an application may transform before persistence (ADR 0083).

    Identity, permissions, run IDs and blob grants stay under runtime control.
    The runtime supplies detached content, so transforming events does not mutate
    objects already delivered to the client. A policy returns the complete record.
    """

    events: list[dict]
    memory: MemoryOutcome | None
    usage: dict
    llm_calls: list[dict]
    title: str | None
    user_text: str | None
    extension_state: dict = field(default_factory=dict)


class PersistencePolicy(Protocol):
    """Awaited after the adapter finishes, before opening the write transaction.

    Raising refuses persistence; no plaintext fallback. The policy must bound its
    external work. Cancellation waits for this preparation and the ensuing commit,
    just as it waits for a commit already in flight. The returned record is written
    back through ``apply_record`` — the one place its fields reach the turn. A policy
    does not by itself change when the title is written: an application whose policy
    transforms the title also sets the runtime's ``defer_title`` flag, or the original
    title lands at first contact and the returned one is ignored as a late duplicate.

    Applies to buffered turn content, not arbitrary extension writes, independent
    uploads, or SDK-managed sessions. Such writers need their own policy. Encryption
    is a separate Database value codec and covers all stored values.

    A policy may declare ``extension_state_keys`` as a tuple of extension IDs whose
    content it prepares. Only those entries are detached and passed to the policy;
    other turn scratch values (including live services) retain their identity. When
    omitted, all extension state is detached, preserving the original contract.
    """

    async def prepare(self, record: TurnRecord) -> TurnRecord: ...


def apply_record(record: TurnRecord, ctx: TurnContext, events: list[dict], usage: dict) -> str | None:
    """Write a prepared record back onto the turn, in place; return its title (ADR 0083).

    The single write-back after ``PersistencePolicy.prepare``. ``events`` and ``usage``
    are the runtime's own lists/dicts, replaced in place so every later reader — the
    persist, the epilogue, post-commit hooks — sees the transformed content through the
    same objects. ``ctx`` receives the memory outcome, model calls, extension state,
    usage and the user/assistant prose. Identity, permissions and run ids are not on the
    record and stay untouched.
    """
    events[:] = record.events
    usage.clear()
    usage.update(record.usage)
    ctx.memory_outcome = record.memory
    ctx.llm_calls = record.llm_calls
    ctx.extras = record.extension_state
    ctx.usage = record.usage
    ctx.user_text = record.user_text
    ctx.assistant_text = assistant_text_from_events(record.events)
    return record.title


def journal_turn_memory(
    journal: MemoryJournalStore,
    tenant_id: str,
    conversation_id: str,
    outcome: MemoryOutcome,
    *,
    base_seq: int | None,
    prior: bytes | None,
    txn: WriteView,
) -> str:
    """One turn's memory into the journal, inside the caller's open turn transaction (ADR 0015).

    The single place that decides *how* a turn's memory is journalled, shared by the two writers
    that persist a turn: the in-process runtime (``rb2.core.runtime``) and the host's commit
    pipeline (``rb2.host.commit_pipeline``, ADR 0127 §4). Two copies of this policy would drift,
    and the one they would drift on — append-vs-checkpoint — decides whether a conversation's
    memory is correct.

    Returns ``"checkpoint"``, ``"entry"`` or ``"none"``.

    Precedence, unchanged from the runtime path it was extracted from: the two outcomes that
    journal nothing (:class:`~rb2.core.adapter.NoMemory`, :class:`~rb2.core.adapter.SelfManaged`)
    are a no-op, so no caller needs a guard of its own. An adapter checkpoint
    (:class:`~rb2.core.adapter.Rewritten` — compaction, adapter-detected divergence) always wins.
    A journal head that moved since ``base_seq`` means a concurrent turn landed first, so appending
    would concatenate against the wrong base and the full state is written as a checkpoint instead.
    :class:`~rb2.core.adapter.AdapterCut` entries append. An :class:`~rb2.core.adapter.AppCut`
    gets the core-side cut against ``prior`` — the state the turn loaded — appending the suffix when
    the turn only added to it and checkpointing when it rewrote it. ``prior=None`` cuts against an
    empty state, which is a checkpoint of the whole thing: correct, merely larger.

    Encryption is the journal's own :class:`~rb2.history.memory_journal.PayloadCipher`, so the
    payload is sealed on the way in wherever the record came from (ADR 0082).
    """
    if isinstance(outcome, NoMemory | SelfManaged):
        return "none"
    sdk, version = outcome.stamp.sdk, outcome.stamp.version

    def head_moved() -> bool:
        """A concurrent turn landed while this one ran. Called only when the outcome is not
        already a rewrite, so a compaction turn does not pay the read to learn what it knows."""
        return journal.head_seq(tenant_id, conversation_id, txn=txn) != base_seq

    if isinstance(outcome, Rewritten) or head_moved():
        journal.append_checkpoint(tenant_id, conversation_id, outcome.full, sdk, version, txn=txn)
        return "checkpoint"
    if isinstance(outcome, AdapterCut):
        for payload in outcome.entries:
            journal.append_entry(tenant_id, conversation_id, payload, sdk, version, txn=txn)
        return "entry"
    kind, payload = journal_delta(json.loads(bytes(prior)) if prior else [], json.loads(outcome.full))
    if kind == "entry":
        journal.append_entry(tenant_id, conversation_id, payload, sdk, version, txn=txn)
    else:
        journal.append_checkpoint(tenant_id, conversation_id, payload, sdk, version, txn=txn)
    # The per-turn write-amplification meter for the ``init_agent`` function shape: a conversation
    # logging ``checkpoint`` every turn is paying full-state writes and should be looked at.
    logger.info("journal write for a served function: %s (conversation=%s)", kind, conversation_id)
    return kind
