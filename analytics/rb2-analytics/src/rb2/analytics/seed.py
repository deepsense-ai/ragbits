"""Synthetic annotated conversations with spend, for looking at aggregations that have something to
show.

This exists because the repo has no data on the axis analytics cares about. Both benchmarks vary turn
*depth* inside a single conversation; neither generates a second conversation, and the largest volume
the test suite exercises is twenty rows in one conversation. A pivot table over that is a pivot table
over nothing — every chart is one bar.

So the generator deliberately produces *breadth*, and produces it unevenly, because a uniform
distribution hides every bug worth catching:

- **Labels are Zipf-ish.** A handful dominate and a long tail barely appears. Uniform labels make a
  broken group-by look fine.
- **Conversations drift.** A share carry a sticky ``seen`` wider than their current labels, so the
  dashboard can compare current and ``seen_only`` populations.
- **Turn counts vary by an order of magnitude**, so a per-conversation attribute that must never be
  summed will visibly blow up if someone sums it.
- **Some conversations are erased gravestones and some are unannotated**, because the denominator
  questions ("what share got labelled") are exactly where a rate goes wrong.
- **A minority of calls use a model with no price row.** ``cost_usd`` is then ``None`` rather than
  ``0``, and ``unpriced_calls`` is non-zero — so the panel's "$1.23 (+ 4 unpriced)" case is visible
  in the demo instead of only in a docstring.

Everything is deterministic given ``seed_value``: the same seed rebuilds identical data, so a demo, a
screenshot and a test all agree.

Writes ``core/*`` directly through the unrestricted infrastructure view, the same access tests and
schema application use. That includes maintaining ``conversations_by_updated`` by hand, which the
table comment reserves for ``HistoryStore._touch_row``: a seeder that skipped it would produce
conversations the app's own list endpoint cannot see, which is a worse lie than the coupling.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from rb2.history.pricing import price_calls
from rb2.history.tables import CONVERSATIONS, CONVERSATIONS_BY_UPDATED, LLM_CALLS, TURNS, to_us

#: ``(label, weight)`` — weights are relative, and deliberately lopsided.
TOPICS = [
    ("billing", 34),
    ("account_access", 21),
    ("product_info", 14),
    ("shipping", 9),
    ("refunds", 7),
    ("integrations", 4),
    ("complaint", 3),
    ("other", 8),
]
LANGUAGES = [("pl", 58), ("en", 31), ("de", 6), ("uk", 3), ("cs", 2)]
SENSITIVE = [("other", 92), ("sensitive", 8)]

AGENTS = ["support_concierge", "billing_agent", "trip_concierge"]

TAXONOMY_VERSIONS = ["v1", "v2"]

#: ``(provider, model, weight)``. The provider is paired with the model rather than drawn separately,
#: because :func:`rb2.history.pricing.resolve_price` matches on both — a mismatched pair would price
#: as ``None`` by accident and silently misrepresent what the unpriced column means.
#:
#: The in-house model is here precisely *because* it has no price row — the seed is a snapshot of
#: LiteLLM's map, which lists no such thing: the demo needs a visible unpriced minority. The other
#: two are seeded in ``MODEL_PRICING``.
MODELS = [
    ("openai", "gpt-4o-mini", 52),
    ("anthropic", "claude-haiku-4-5", 33),
    ("acme", "in-house-7b", 15),
]


@dataclass(frozen=True)
class SeedStats:
    conversations: int
    annotated: int
    gravestones: int
    turns: int
    llm_calls: int
    drifted: int
    first_at: datetime
    last_at: datetime

    def as_dict(self) -> dict:
        return {
            "conversations": self.conversations,
            "annotated": self.annotated,
            "gravestones": self.gravestones,
            "turns": self.turns,
            "llm_calls": self.llm_calls,
            "drifted": self.drifted,
            "first_at": self.first_at.isoformat(),
            "last_at": self.last_at.isoformat(),
        }


def _weighted(rng: random.Random, choices: list[tuple[str, int]]) -> str:
    return rng.choices([c for c, _ in choices], weights=[w for _, w in choices], k=1)[0]


def _model(rng: random.Random) -> tuple[str, str]:
    provider, model, _ = rng.choices(MODELS, weights=[w for _, _, w in MODELS], k=1)[0]
    return provider, model


def _multi(rng: random.Random, choices: list[tuple[str, int]], *, max_extra: int) -> list[str]:
    """A primary label plus zero or more distinct secondaries, drawn from the same weights."""
    labels = [_weighted(rng, choices)]
    for _ in range(rng.randint(0, max_extra)):
        candidate = _weighted(rng, choices)
        if candidate not in labels:
            labels.append(candidate)
    return labels


def _record(
    rng: random.Random, labels: list[str], choices: list[tuple[str, int]], turn_index: int, *, drift: bool
) -> dict:
    """One stored dimension record, in the shape ``merge_annotations`` produces.

    When ``drift`` is set, ``seen`` gains labels the conversation no longer carries — the trace of an
    earlier turn's classification, which is all the stored shape retains of its own history.
    """
    seen = set(labels)
    if drift:
        for _ in range(rng.randint(1, 2)):
            seen.add(_weighted(rng, choices))
    return {
        "main": labels[0],
        "additional": labels[1:],
        "seen": sorted(seen),
        "version": rng.choice(TAXONOMY_VERSIONS) if rng.random() < 0.25 else TAXONOMY_VERSIONS[0],
        "turn_index": turn_index,
    }


def seed(
    db: Any,
    *,
    tenant_id: str = "demo-tenant",
    conversations: int = 400,
    days: int = 45,
    seed_value: int = 20260805,
    unannotated_share: float = 0.12,
    gravestone_share: float = 0.04,
    drift_share: float = 0.30,
    now: datetime | None = None,
    agents: Sequence[str] | None = None,
) -> SeedStats:
    """Write ``conversations`` conversations, with turns and priced calls, spread back over ``days``.

    Returns what it wrote. Idempotent only in that the same seed overwrites the same keys — it does
    not clear pre-existing data, so run it into a scratch database.

    One write transaction per conversation, not per turn: a transaction per row turned a 400-row seed
    into thousands of commits, and the whole conversation is one logical unit anyway.
    """
    rng = random.Random(seed_value)
    agents = agents or AGENTS
    now = now or datetime.now(timezone.utc)
    window_start = now - timedelta(days=days)

    n_annotated = n_gravestones = n_turns = n_calls = n_drifted = 0
    first_at, last_at = now, window_start

    for i in range(conversations):
        conversation_id = f"seed-{i:05d}"
        agent = rng.choice(agents)
        user_id = f"user-{rng.randint(1, max(2, conversations // 8)):04d}"

        # Skew activity toward recent days so a time series has a visible slope rather than noise.
        age_days = days * (rng.random() ** 1.7)
        created_at = window_start + timedelta(days=days - age_days, seconds=rng.randint(0, 86_399))

        # An order of magnitude of spread, so anything that wrongly sums a per-conversation attribute
        # produces an obviously absurd number rather than a subtly wrong one.
        turn_count = max(1, int(rng.choices([2, 5, 12, 40], weights=[45, 32, 18, 5], k=1)[0] * rng.uniform(0.5, 1.5)))

        # One model per conversation, so `ConversationFact.model` is usually a real value rather than
        # None-because-mixed — with a minority switching mid-thread to exercise the mixed case.
        provider, model = _model(rng)
        switches = rng.random() < 0.15

        turns: list[tuple[int, dict]] = []
        calls: list[tuple[int, int, dict]] = []
        turn_at = created_at
        for turn_index in range(turn_count):
            turn_at = turn_at + timedelta(seconds=rng.randint(20, 900))
            if switches and turn_index == turn_count // 2:
                provider, model = _model(rng)
            input_tokens = rng.randint(200, 4_000)
            output_tokens = rng.randint(50, 900)
            cached_tokens = rng.randint(50, 1_500) if rng.random() < 0.35 else None
            cache_write_tokens = rng.randint(50, 800) if rng.random() < 0.15 else None
            turns.append(
                (
                    turn_index,
                    {
                        "sdk": agent,
                        "provider": provider,
                        "model": model,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "total_tokens": None,
                        "cached_tokens": cached_tokens,
                        "tool_calls": rng.randint(0, 3),
                        "latency_ms": rng.randint(400, 9_000),
                        "status": "error" if rng.random() < 0.03 else "ok",
                        "error": None,
                        "raw": {},
                        "actor_user_id": user_id,
                        "created_at": turn_at,
                    },
                )
            )
            # A turn is one or two model calls (a tool round trip makes it two). The call rows are
            # what spend is priced from — `turns` carries usage, but `llm_calls` is the cost grain.
            for call_index in range(1 if rng.random() < 0.7 else 2):
                calls.append(
                    (
                        turn_index,
                        call_index,
                        {
                            "sdk": agent,
                            "provider": provider,
                            "model": model,
                            "agent_id": None,
                            "provider_response_id": f"resp-{i:05d}-{turn_index}-{call_index}",
                            "input_tokens": input_tokens if call_index == 0 else rng.randint(200, 4_000),
                            "output_tokens": output_tokens if call_index == 0 else rng.randint(50, 900),
                            "cached_tokens": cached_tokens,
                            "cache_write_tokens": cache_write_tokens,
                            "raw": {},
                            "created_at": turn_at,
                        },
                    )
                )

        updated_at = turns[-1][1]["created_at"]
        first_at, last_at = min(first_at, created_at), max(last_at, updated_at)

        roll = rng.random()
        is_gravestone = roll < gravestone_share
        is_unannotated = not is_gravestone and roll < gravestone_share + unannotated_share

        metadata: dict | None
        if is_gravestone:
            metadata = None
            n_gravestones += 1
        elif is_unannotated:
            metadata = {}
        else:
            # The dimension's stamp names the turn that last wrote it — not always the final turn,
            # since the classifier runs post-commit and best-effort and can miss one.
            stamped = rng.randint(max(0, turn_count - 3), turn_count - 1)
            drifted = rng.random() < drift_share
            metadata = {
                "annotations": {
                    "topic": _record(rng, _multi(rng, TOPICS, max_extra=2), TOPICS, stamped, drift=drifted),
                    "language": _record(rng, _multi(rng, LANGUAGES, max_extra=1), LANGUAGES, stamped, drift=drifted),
                    "sensitive": _record(rng, [_weighted(rng, SENSITIVE)], SENSITIVE, stamped, drift=False),
                }
            }
            n_annotated += 1
            n_drifted += 1 if drifted else 0

        # Stamped as the store stamps a live call (ADR 0124): the seeded spend is what a real
        # deployment would have recorded, unpriced minority included.
        stamps = price_calls([row for _, _, row in calls])
        with db.write_sync() as txn:
            for turn_index, row in turns:
                txn.put(TURNS, (tenant_id, conversation_id, turn_index, 0), row)
            for (turn_index, call_index, row), (cost_usd, price_ref) in zip(calls, stamps, strict=True):
                row.update(cost_usd=cost_usd, price_ref=price_ref)
                txn.put(LLM_CALLS, (tenant_id, conversation_id, turn_index, call_index), row)
            txn.put(
                CONVERSATIONS,
                (tenant_id, conversation_id),
                {
                    "sdk": agent,
                    "user_id": None if is_gravestone else user_id,
                    "agent_id": None,
                    "status": "deleted" if is_gravestone else "active",
                    "title": None if is_gravestone else f"Conversation {i}",
                    "provider_session_id": None,
                    "metadata": metadata,
                    "created_at": created_at,
                    "updated_at": updated_at,
                },
            )
            txn.put(CONVERSATIONS_BY_UPDATED, (tenant_id, to_us(updated_at), conversation_id), {})
        n_turns += len(turns)
        n_calls += len(calls)

    return SeedStats(
        conversations=conversations,
        annotated=n_annotated,
        gravestones=n_gravestones,
        turns=n_turns,
        llm_calls=n_calls,
        drifted=n_drifted,
        first_at=first_at,
        last_at=last_at,
    )
