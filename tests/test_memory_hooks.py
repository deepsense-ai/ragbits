"""The turn hooks' timing: extraction starts in before_turn and after_commit only persists."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from rb2.core.usage import bind_llm_call_sink, record_llm_calls, reset_llm_call_sink
from rb2.db import Database
from rb2.memory import FernetMemoryCipher, MemoryCandidate, MemoryEntry, MemoryPolicy, MemoryTurn, memory
from rb2.memory.hooks import MEMORY_PROPOSED_EVENT, MEMORY_SAVED_EVENT, MemoryHooks
from rb2.memory.store import EXTENSION_ID

KEY = Fernet.generate_key().decode()


class RecordingPolicy(MemoryPolicy):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def extract(self, turn: MemoryTurn, existing: Sequence[MemoryEntry]) -> list[MemoryCandidate]:
        self.calls.append(turn.user_text)
        await self.release.wait()
        return [MemoryCandidate(content=f"said: {turn.user_text}")]


@pytest.fixture
def policy() -> RecordingPolicy:
    return RecordingPolicy()


@pytest.fixture
def hooks(policy: RecordingPolicy) -> MemoryHooks:
    extension = memory(cipher=FernetMemoryCipher(KEY), policy=policy)
    assert isinstance(extension.hooks, MemoryHooks)
    return extension.hooks


@pytest.fixture
def ctx(tenant: str) -> Any:
    return SimpleNamespace(
        principal=SimpleNamespace(tenant_key=tenant, user_id="alice"),
        channel_id="web",
        conversation_id="conv-1",
        user_text="I prefer tea",
        extras={},
    )


def _extraction(hooks: MemoryHooks, ctx: Any) -> asyncio.Task:
    return hooks._extractions[(ctx.principal.tenant_key, ctx.conversation_id)].task


async def _after_commit(hooks: MemoryHooks, ctx: Any) -> list[Any]:
    emitted: list[Any] = []

    async def emit(event: Any) -> None:
        emitted.append(event)

    await hooks.after_commit(ctx, 0, emit)
    return emitted


async def test_extraction_starts_in_before_turn(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database
) -> None:
    await hooks.before_turn(ctx, db_conn)
    await asyncio.sleep(0)

    assert policy.calls == ["I prefer tea"]
    await _extraction(hooks, ctx)


async def test_after_commit_persists_the_started_extraction_without_extracting_again(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database, tenant: str
) -> None:
    await hooks.before_turn(ctx, db_conn)
    emitted = await _after_commit(hooks, ctx)

    assert policy.calls == ["I prefer tea"]
    assert [event.name for event in emitted] == [MEMORY_SAVED_EVENT]
    stored = await ctx.extras[EXTENSION_ID]["service"].store.alist(tenant, "alice")
    assert [entry.content for entry in stored] == ["said: I prefer tea"]


async def test_after_commit_persists_nothing_when_memory_was_switched_off_mid_turn(
    hooks: MemoryHooks, ctx: Any, db_conn: Database, tenant: str
) -> None:
    await hooks.before_turn(ctx, db_conn)
    store = ctx.extras[EXTENSION_ID]["service"].store
    await store.aset_user_enabled(tenant, "alice", False)

    emitted = await _after_commit(hooks, ctx)

    assert emitted == []
    assert await store.alist(tenant, "alice") == []


async def test_an_abandoned_turn_cancels_the_extraction(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database
) -> None:
    policy.release.clear()
    await hooks.before_turn(ctx, db_conn)
    extraction = _extraction(hooks, ctx)

    hooks.on_turn_abandoned(ctx)
    await asyncio.sleep(0)

    assert extraction.cancelled()


async def test_a_blank_message_starts_no_extraction(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database
) -> None:
    ctx.user_text = "   "
    await hooks.before_turn(ctx, db_conn)

    assert (ctx.principal.tenant_key, ctx.conversation_id) not in hooks._extractions
    assert policy.calls == []


class BillingPolicy(RecordingPolicy):
    async def extract(self, turn: MemoryTurn, existing: Sequence[MemoryEntry]) -> list[MemoryCandidate]:
        record_llm_calls([{"model": "mini", "purpose": "memory"}])
        return await super().extract(turn, existing)


async def test_an_extraction_finishing_after_the_turn_is_billed_through_the_commit(ctx: Any, db_conn: Database) -> None:
    policy = BillingPolicy()
    extension = memory(cipher=FernetMemoryCipher(KEY), policy=policy)
    assert isinstance(extension.hooks, MemoryHooks)
    turn_phase: list[dict] = []
    commit_phase: list[dict] = []

    token = bind_llm_call_sink(turn_phase.extend)
    try:
        await extension.hooks.before_turn(ctx, db_conn)
    finally:
        reset_llm_call_sink(token)
    token = bind_llm_call_sink(commit_phase.extend)
    try:
        await _after_commit(extension.hooks, ctx)
    finally:
        reset_llm_call_sink(token)

    assert turn_phase == []
    assert [row["purpose"] for row in commit_phase] == ["memory"]


async def test_a_cancelled_turn_stops_its_extraction_and_bills_what_it_spent(ctx: Any, db_conn: Database) -> None:
    policy = BillingPolicy()
    policy.release.clear()
    extension = memory(cipher=FernetMemoryCipher(KEY), policy=policy)
    assert isinstance(extension.hooks, MemoryHooks)
    await extension.hooks.before_turn(ctx, db_conn)
    extraction = _extraction(extension.hooks, ctx)
    await asyncio.sleep(0)
    turn_phase: list[dict] = []

    token = bind_llm_call_sink(turn_phase.extend)
    try:
        extension.hooks.on_turn_abandoned(ctx)
    finally:
        reset_llm_call_sink(token)
    await asyncio.gather(extraction, return_exceptions=True)

    assert extraction.cancelled()
    assert [row["purpose"] for row in turn_phase] == ["memory"]


async def test_an_extraction_of_text_the_policy_redacted_is_redone_on_the_committed_text(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database, tenant: str
) -> None:
    ctx.user_text = "my phone is 600100200"
    await hooks.before_turn(ctx, db_conn)
    await _extraction(hooks, ctx)
    ctx.user_text = "my phone is [PHONE]"  # what the persistence policy committed

    emitted = await _after_commit(hooks, ctx)

    assert policy.calls == ["my phone is 600100200", "my phone is [PHONE]"]
    assert [event.value["summary"] for event in emitted] == ["said: my phone is [PHONE]"]


async def test_a_proposing_channel_gets_candidates_and_nothing_is_stored(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database, tenant: str
) -> None:
    ctx.channel_id = "slack"
    await hooks.before_turn(ctx, db_conn)
    emitted = await _after_commit(hooks, ctx)

    (event,) = emitted
    assert event.name == MEMORY_PROPOSED_EVENT
    assert [c["content"] for c in event.value["candidates"]] == ["said: I prefer tea"]
    service = ctx.extras[EXTENSION_ID]["service"]
    assert await service.store.alist(tenant, "alice") == []

    turn = MemoryTurn(tenant_id=tenant, user_id="alice", conversation_id="conv-1", user_text="I prefer tea")
    accepted = [MemoryCandidate.from_payload(c) for c in event.value["candidates"]]
    saved = await service.accept(turn, accepted)
    assert [s.content for s in saved] == ["said: I prefer tea"]
    assert [e.content for e in await service.store.alist(tenant, "alice")] == ["said: I prefer tea"]


async def test_a_proposal_applies_a_reinforcement_and_proposes_only_new_content(
    hooks: MemoryHooks, ctx: Any, db_conn: Database, tenant: str
) -> None:
    ctx.channel_id = "slack"
    await hooks.before_turn(ctx, db_conn)
    await _after_commit(hooks, ctx)
    service = ctx.extras[EXTENSION_ID]["service"]
    turn = MemoryTurn(tenant_id=tenant, user_id="alice", conversation_id="conv-1", user_text="I prefer tea")
    await service.accept(turn, [MemoryCandidate(content="said: I prefer tea")])
    (stored,) = await service.store.alist(tenant, "alice")

    proposals = await service.propose(turn, [stored], [MemoryCandidate(content="said: I prefer tea")])
    assert proposals == []
    (again,) = await service.store.alist(tenant, "alice")
    assert again.reinforce_count == stored.reinforce_count + 1


def test_a_candidate_survives_its_payload() -> None:
    candidate = MemoryCandidate(content="x", action="update", target_id="m1", confidence=0.9, trigger="t")
    assert MemoryCandidate.from_payload(candidate.to_payload()) == candidate
