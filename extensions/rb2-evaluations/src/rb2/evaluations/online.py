"""Online evaluation: score live conversations after their turns, for Analytics (ADR 0271).

A definition saved with ``online: true`` is applied to production traffic as it happens, not only to
an operator's queued run. After every committed turn the conversation is *offered* to the scorer —
an ``after_commit`` hook that only enqueues, so a turn never waits on a judge. A worker then reads the
conversation once, checks each online definition's filters and sample against it, measures it with
the definition's metrics and keeps the **latest** scores per ``(conversation, definition)`` — the
whole conversation is re-scored, so the newest row describes the conversation as it now stands.

Bounded on purpose: one conversation is pending at most once however many turns it takes, the queue
holds :data:`MAX_PENDING` conversations and drops (and counts) what arrives beyond that, and scoring
shares the queued runs' metric timeout. ``max_conversations`` is a queued run's cap and does not
apply here; ``sample_percent`` does, so a costly judge can watch a share of traffic. Delivery is
process-local: an offer pending when the process stops is lost, and ``dropped`` counts only this
process's drops.

**Freshness** (ADR 0287, amending ADR 0271): a stored row names the snapshot it measured —
``snapshot_at`` (the conversation's ``updated_at`` when read) and ``definition_revision`` (the
definition's ``updated_at``). The judge runs outside any transaction; the write transaction then
rereads both and drops the result when the conversation is gone, deleted or replay-removed, when the
definition was deleted, switched off online or revised since, or when the stored row already has a
newer-or-equal snapshot of the same revision — so a slow, older result never overwrites a newer one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from rb2.ext import TurnHooks
from rb2.ext.record import CONVERSATIONS

from .model import Definition, MetricError
from .selection import _matches, readable, snapshot
from .store import DEFINITIONS, ONLINE

logger = logging.getLogger("serve")

#: Conversations waiting to be scored; a turn arriving beyond this is dropped and counted.
MAX_PENDING = 1000


def sampled(filters, tenant: str, conversation_id: str) -> bool:
    """The same stable sample a queued run draws, so one seed means one population."""
    digest = hashlib.sha256(json.dumps([filters.sample_seed, tenant, conversation_id]).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 * 100 < filters.sample_percent


def eligible(definition: Definition, row, view, conversation) -> bool:
    filters = definition.filters
    if not _matches(row, filters, view):
        return False
    count = len(conversation.messages)
    if count < filters.min_messages or (filters.max_messages is not None and count > filters.max_messages):
        return False
    return set(filters.tools).issubset(conversation.tools)


class OnlineScorer:
    """The queue and worker behind online definitions; owned by the evaluation service."""

    def __init__(self, service) -> None:
        self.service = service
        self.pending: dict[tuple[str, str], None] = {}
        self.wake = asyncio.Event()
        #: Offers this process could not queue (the queue was full); reported, never retried.
        self.dropped = 0
        self.offered = 0
        #: Score rows written, and results discarded as obsolete by the freshness checks.
        self.stored = 0
        self.discarded = 0
        self.worker: asyncio.Task | None = None
        self.stopping = False

    def coverage(self) -> dict:
        """This process's delivery counters since it started (process-local, ADR 0271)."""
        return {
            "pending": len(self.pending),
            "dropped": self.dropped,
            "offered": self.offered,
            "stored": self.stored,
            "discarded": self.discarded,
            "max_pending": MAX_PENDING,
        }

    def offer(self, tenant: str, conversation_id: str) -> None:
        key = (tenant, conversation_id)
        self.offered += 1
        if key in self.pending:
            return
        if len(self.pending) >= MAX_PENDING:
            self.dropped += 1
            return
        self.pending[key] = None
        self.wake.set()

    def start(self) -> None:
        self.worker = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop the worker, even if one cancellation is lost.

        On Python 3.10 a cancellation that lands inside ``asyncio.wait_for`` as the metric finishes
        can be swallowed; the worker would then go back to waiting and a single ``cancel()`` +
        ``gather`` would wait forever. ``stopping`` ends the loop, and the cancel is repeated until
        the task is done.
        """
        self.stopping = True
        self.wake.set()
        if self.worker is not None:
            while not self.worker.done():
                self.worker.cancel()
                await asyncio.wait({self.worker}, timeout=0.1)
            self.worker = None

    async def _run(self) -> None:
        while not self.stopping:
            if not self.pending:
                self.wake.clear()
                await self.wake.wait()
                continue
            key = next(iter(self.pending))
            del self.pending[key]
            try:
                await self.score(*key)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("online evaluation failed (conversation=%s)", key[1])

    async def score(self, tenant: str, conversation_id: str) -> int:
        """Score one conversation with every online definition it matches; how many matched."""
        service = self.service

        def read(view):
            row = view.get(CONVERSATIONS, (tenant, conversation_id))
            definitions = []
            for _, saved in view.prefix(DEFINITIONS):
                if saved.get("online"):
                    definition = Definition.model_validate(
                        {k: v for k, v in saved.items() if k not in {"id", "updated_at"}}
                    )
                    if sampled(definition.filters, tenant, conversation_id):
                        definitions.append((saved["id"], saved.get("updated_at"), definition))
            if not definitions or not readable(row):
                return None, None, []
            conversation = snapshot(view, tenant, conversation_id)
            if conversation is None:
                return None, None, []
            # The snapshot and its revision come from the same read view, so they describe each other.
            return (
                conversation,
                row.get("updated_at"),
                [entry for entry in definitions if eligible(entry[2], row, view, conversation)],
            )

        conversation, snapshot_at, matched = await service.db.aread(read)
        for definition_id, revision, definition in matched:
            scores = []
            for spec in definition.metrics:
                scores.append({**(await self._measure(spec, conversation)), "metric": spec.metric})
            row = {
                "definition": definition.name,
                "scores": scores,
                "scored_at": _now(),
                "metric_versions": {m.metric: service.version_of(m.metric) for m in definition.metrics},
                "metric_scales": {m.metric: service.scale_of(m.metric) for m in definition.metrics},
                "snapshot_at": snapshot_at,
                "definition_revision": revision,
            }
            # Measured above, outside any transaction; only the freshness check and the put are inside.
            stored = await service.write(
                lambda txn, d=definition_id, r=row: store_fresh(txn, tenant, conversation_id, d, r)
            )
            if stored:
                self.stored += 1
            else:
                self.discarded += 1
        return len(matched)

    async def _measure(self, spec, conversation) -> dict:
        try:
            value = await asyncio.wait_for(self.service._measure(spec, conversation), self.service.metric_timeout)
            return self.service.score(spec, value)
        except asyncio.TimeoutError:
            return self.service.failure(spec, MetricError("Metric timed out"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return self.service.failure(spec, exc)


def _now() -> str:
    from .service import now

    return now()


def not_before(a, b) -> bool:
    """``a >= b`` for two snapshot stamps (datetimes, or strings in hand-written rows)."""
    try:
        return a >= b
    except TypeError:
        return str(a) >= str(b)


def store_fresh(txn, tenant, conversation_id, definition_id, row) -> bool:
    """Store ``row`` unless it is obsolete; whether it was stored (contract §2 Freshness)."""
    # Erasure and retention win over a judge that answered after the conversation went away.
    if not readable(txn.get(CONVERSATIONS, (tenant, conversation_id))):
        return False
    saved = txn.get(DEFINITIONS, (definition_id,))
    if saved is None or not saved.get("online") or saved.get("updated_at") != row["definition_revision"]:
        return False
    key = (tenant, conversation_id, definition_id)
    existing = txn.get(ONLINE, key)
    if (
        existing is not None
        and existing.get("definition_revision") == row["definition_revision"]
        and existing.get("snapshot_at") is not None
        and not_before(existing["snapshot_at"], row["snapshot_at"])
    ):
        return False
    txn.put(ONLINE, key, row)
    return True


class OnlineHooks(TurnHooks):
    """``after_commit``: offer the conversation to the scorer. Enqueues only — never waits."""

    def __init__(self) -> None:
        self.scorer: OnlineScorer | None = None

    async def after_commit(self, ctx, turn_index, emit) -> None:
        if self.scorer is not None:
            self.scorer.offer(ctx.tenant_id, ctx.conversation_id)
