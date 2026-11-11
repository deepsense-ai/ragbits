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
apply here; ``sample_percent`` does, so a costly judge can watch a share of traffic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math

from rb2.ext import TurnHooks
from rb2.ext.record import CONVERSATIONS

from .model import Definition, Score
from .selection import _matches, snapshot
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
        self.dropped = 0
        self.worker: asyncio.Task | None = None

    def offer(self, tenant: str, conversation_id: str) -> None:
        key = (tenant, conversation_id)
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
        if self.worker is not None:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None

    async def _run(self) -> None:
        while True:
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
                        definitions.append((saved["id"], definition))
            if not definitions or row is None:
                return None, []
            conversation = snapshot(view, tenant, conversation_id)
            if conversation is None:
                return None, []
            return conversation, [
                (definition_id, definition)
                for definition_id, definition in definitions
                if eligible(definition, row, view, conversation)
            ]

        conversation, matched = await service.db.aread(read)
        for definition_id, definition in matched:
            scores = []
            for spec in definition.metrics:
                scores.append({**(await self._measure(spec, conversation)), "metric": spec.metric})
            row = {
                "definition": definition.name,
                "scores": scores,
                "scored_at": _now(),
                "metric_versions": {m.metric: service.version_of(m.metric) for m in definition.metrics},
            }
            await service.write(lambda txn, d=definition_id, r=row: _store(txn, tenant, conversation_id, d, r))
        return len(matched)

    async def _measure(self, spec, conversation) -> dict:
        try:
            value = await asyncio.wait_for(self.service._measure(spec, conversation), self.service.metric_timeout)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError("Metric must return a finite number")
            passed = (
                None
                if spec.minimum is None and spec.maximum is None
                else (spec.minimum is None or value >= spec.minimum) and (spec.maximum is None or value <= spec.maximum)
            )
            score = Score(metric_id=spec.id, value=value, passed=passed)
        except asyncio.TimeoutError:
            score = Score(metric_id=spec.id, error="Metric timed out")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            score = Score(metric_id=spec.id, error=f"Metric raised {type(exc).__name__}")
        return score.model_dump(mode="json")


def _now() -> str:
    from .service import now

    return now()


def _store(txn, tenant, conversation_id, definition_id, row) -> None:
    # Erasure and retention win over a judge that answered after the conversation went away.
    current = txn.get(CONVERSATIONS, (tenant, conversation_id))
    if current is None or current.get("status") == "deleted" or current.get("replay_removed_at") is not None:
        return
    txn.put(ONLINE, (tenant, conversation_id, definition_id), row)


class OnlineHooks(TurnHooks):
    """``after_commit``: offer the conversation to the scorer. Enqueues only — never waits."""

    def __init__(self) -> None:
        self.scorer: OnlineScorer | None = None

    async def after_commit(self, ctx, turn_index, emit) -> None:
        if self.scorer is not None:
            self.scorer.offer(ctx.tenant_id, ctx.conversation_id)
