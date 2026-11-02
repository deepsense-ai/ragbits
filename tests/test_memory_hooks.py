"""The turn hooks' timing and consent: extraction starts in before_turn, and after_commit saves or
holds what it found by the user's consent mode."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from rb2.core.usage import bind_llm_call_sink, record_llm_calls, reset_llm_call_sink
from rb2.db import Database
from rb2.memory import (
    GROUP_TURN_BLOCK,
    ConsentMode,
    FernetMemoryCipher,
    MemoryCandidate,
    MemoryEntry,
    MemoryLayer,
    MemoryPolicy,
    MemoryProvenance,
    MemoryTurn,
    MemoryType,
    memory,
)
from rb2.memory.hooks import MEMORY_PROPOSED_EVENT, MEMORY_SAVED_EVENT, MEMORY_WITHHELD_EVENT, MemoryHooks
from rb2.memory.store import EXTENSION_ID

KEY = Fernet.generate_key().decode()
PHONE = "600100200"
PHONE_REFUSAL = "This holds a phone number."


class RecordingPolicy(MemoryPolicy):
    """Extracts what the user said, and screens every text as a redaction model that finds phone
    numbers would, recording what it was shown."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.screened: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def extract(self, turn: MemoryTurn, existing: Sequence[MemoryEntry]) -> list[MemoryCandidate]:
        self.calls.append(turn.user_text)
        await self.release.wait()
        return [MemoryCandidate(content=f"said: {turn.user_text}")]

    async def screen(self, content: str) -> str | None:
        self.screened.append(content)
        return PHONE_REFUSAL if PHONE in content else None


@pytest.fixture
def policy() -> RecordingPolicy:
    return RecordingPolicy()


@pytest.fixture
def hooks(policy: RecordingPolicy) -> MemoryHooks:
    extension = memory(cipher=FernetMemoryCipher(KEY), policy=policy)
    assert isinstance(extension.hooks, MemoryHooks)
    return extension.hooks


@pytest.fixture
def ask_hooks(policy: RecordingPolicy) -> MemoryHooks:
    extension = memory(
        cipher=FernetMemoryCipher(KEY),
        policy=policy,
        consent_default=ConsentMode.ASK,
        consent_allowed=(ConsentMode.ASK, ConsentMode.AUTO),
    )
    assert isinstance(extension.hooks, MemoryHooks)
    return extension.hooks


@pytest.fixture
def ctx(tenant: str) -> Any:
    return SimpleNamespace(
        principal=SimpleNamespace(tenant_key=tenant, user_id="alice"),
        channel_id="web",
        conversation_id="conv-1",
        user_text="I prefer tea",
        owner_user_id=None,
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


class TeamChannelPolicy(RecordingPolicy):
    def shares_channel(self, channel_id: str | None) -> bool:
        return channel_id == "team"


async def _private_and_shared(hooks: MemoryHooks, db: Database, tenant: str) -> tuple[str, str]:
    store = hooks.extension.service_for(db).store
    fields = {"memory_type": MemoryType.FACT, "layer": MemoryLayer.EXPLICIT, "provenance": MemoryProvenance.USER_EDIT}
    private = await store.acreate(tenant, "alice", content="My salary is private", **fields)
    shared = await store.acreate(tenant, "alice", content="I lead the Atlas project", **fields)
    await store.aupdate(tenant, "alice", shared.id, shareable=True)
    return private.id, shared.id


@pytest.mark.parametrize(("channel_id", "owner_user_id"), [("team", None), ("web", "bob")])
async def test_a_group_turn_uses_only_shared_entries_and_saves_nothing(
    channel_id: str, owner_user_id: str | None, ctx: Any, db_conn: Database, tenant: str
) -> None:
    policy = TeamChannelPolicy()
    hooks = memory(cipher=FernetMemoryCipher(KEY), policy=policy).hooks
    assert isinstance(hooks, MemoryHooks)
    _, shared = await _private_and_shared(hooks, db_conn, tenant)
    ctx.channel_id, ctx.owner_user_id = channel_id, owner_user_id

    await hooks.before_turn(ctx, db_conn)
    emitted = await _after_commit(hooks, ctx)

    assert [entry.id for entry in ctx.extras[EXTENSION_ID]["prepared"].injected] == [shared]
    [marker] = [block for block in ctx.extras[EXTENSION_ID]["prepared"].blocks if block.kind == GROUP_TURN_BLOCK]
    assert marker.text() == ""
    assert policy.calls == [] and emitted == []
    assert len(await hooks.extension.service_for(db_conn).store.alist(tenant, "alice")) == 2


async def test_a_private_turn_uses_every_entry(ctx: Any, db_conn: Database, tenant: str) -> None:
    hooks = memory(cipher=FernetMemoryCipher(KEY), policy=TeamChannelPolicy()).hooks
    assert isinstance(hooks, MemoryHooks)
    entries = await _private_and_shared(hooks, db_conn, tenant)

    await hooks.before_turn(ctx, db_conn)
    await _extraction(hooks, ctx)

    assert {entry.id for entry in ctx.extras[EXTENSION_ID]["prepared"].injected} == set(entries)
    assert GROUP_TURN_BLOCK not in {block.kind for block in ctx.extras[EXTENSION_ID]["prepared"].blocks}


async def test_a_locations_own_turn_uses_its_whole_corpus_on_a_shared_channel(
    ctx: Any, db_conn: Database, tenant: str
) -> None:
    """[ADR 0197] A location's corpus is the location's, so a channel the policy shares does not narrow it —
    only a guest in another account's conversation would."""
    hooks = memory(cipher=FernetMemoryCipher(KEY), policy=TeamChannelPolicy()).hooks
    assert isinstance(hooks, MemoryHooks)
    entries = await _private_and_shared(hooks, db_conn, tenant)
    ctx.principal.is_service_account = True  # the corpus `alice` stands in for a location's account here
    ctx.channel_id = "team"

    await hooks.before_turn(ctx, db_conn)
    await _extraction(hooks, ctx)

    assert {entry.id for entry in ctx.extras[EXTENSION_ID]["prepared"].injected} == set(entries)
    assert GROUP_TURN_BLOCK not in {block.kind for block in ctx.extras[EXTENSION_ID]["prepared"].blocks}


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


async def test_a_turn_committed_without_text_cancels_its_extraction(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database
) -> None:
    policy.release.clear()
    await hooks.before_turn(ctx, db_conn)
    extraction = _extraction(hooks, ctx)
    ctx.user_text = None

    assert await _after_commit(hooks, ctx) == []
    await asyncio.sleep(0)

    assert extraction.cancelled() and hooks._extractions == {}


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


async def test_extraction_reads_the_message_once_as_written_and_the_screen_judges_its_candidate(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database, tenant: str
) -> None:
    ctx.user_text = f"my phone is {PHONE}"
    await hooks.before_turn(ctx, db_conn)
    await _extraction(hooks, ctx)
    ctx.user_text = "my phone is [PHONE]"  # what the persistence policy committed

    emitted = await _after_commit(hooks, ctx)

    assert policy.calls == [f"my phone is {PHONE}"]
    assert policy.screened == [f"said: my phone is {PHONE}"]
    assert [(event.name, event.value) for event in emitted] == [(MEMORY_WITHHELD_EVENT, {"reason": PHONE_REFUSAL})]
    assert await hooks.extension.service_for(db_conn).store.alist(tenant, "alice") == []


async def test_a_cancelled_extraction_is_redone_on_the_message_as_written(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database
) -> None:
    policy.release.clear()
    await hooks.before_turn(ctx, db_conn)
    extraction = _extraction(hooks, ctx)
    await asyncio.sleep(0)  # the extraction starts and waits on the policy
    extraction.cancel()
    await asyncio.gather(extraction, return_exceptions=True)
    ctx.user_text = "I prefer [DRINK]"  # what the persistence policy committed
    policy.release.set()

    emitted = await _after_commit(hooks, ctx)

    assert policy.calls == ["I prefer tea", "I prefer tea"]
    assert [event.value["summary"] for event in emitted] == ["said: I prefer tea"]


async def test_ask_mode_holds_the_candidates_as_proposals_and_stores_no_entry(
    ask_hooks: MemoryHooks, ctx: Any, db_conn: Database, tenant: str
) -> None:
    await ask_hooks.before_turn(ctx, db_conn)
    emitted = await _after_commit(ask_hooks, ctx)

    store = ctx.extras[EXTENSION_ID]["service"].store
    [proposal] = await store.alist_proposals(tenant, "alice", "conv-1")
    assert [event.name for event in emitted] == [MEMORY_PROPOSED_EVENT]
    assert emitted[0].value["proposal_id"] == proposal.id
    assert emitted[0].value["summary"] == "said: I prefer tea"
    assert await store.alist(tenant, "alice") == []


async def test_a_user_who_chose_auto_saves_at_once_under_an_ask_default(
    ask_hooks: MemoryHooks, ctx: Any, db_conn: Database, tenant: str
) -> None:
    await ask_hooks.extension.service_for(db_conn).set_switch(tenant, "alice", enabled=None, consent=ConsentMode.AUTO)

    await ask_hooks.before_turn(ctx, db_conn)
    emitted = await _after_commit(ask_hooks, ctx)

    assert [event.name for event in emitted] == [MEMORY_SAVED_EVENT]
    assert await ctx.extras[EXTENSION_ID]["service"].store.alist_proposals(tenant, "alice") == []


async def test_ask_mode_reinforces_a_restatement_at_once(
    ask_hooks: MemoryHooks, ctx: Any, db_conn: Database, tenant: str
) -> None:
    store = ask_hooks.extension.service_for(db_conn).store
    stored = await store.acreate(
        tenant,
        "alice",
        content="said: I prefer tea",
        memory_type=MemoryType.PREFERENCE,
        layer=MemoryLayer.INFERRED,
        provenance=MemoryProvenance.USER_TURN,
    )

    await ask_hooks.before_turn(ctx, db_conn)
    emitted = await _after_commit(ask_hooks, ctx)

    assert emitted == []
    assert (await store.aget(tenant, "alice", stored.id)).reinforce_count == 1
    assert await store.alist_proposals(tenant, "alice") == []


async def test_ask_mode_proposes_nothing_the_screen_refuses_and_says_why(
    ask_hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database, tenant: str
) -> None:
    ctx.user_text = f"my phone is {PHONE}"
    await ask_hooks.before_turn(ctx, db_conn)
    await _extraction(ask_hooks, ctx)
    ctx.user_text = "my phone is [PHONE]"  # what the persistence policy committed

    emitted = await _after_commit(ask_hooks, ctx)

    assert [(event.name, event.value) for event in emitted] == [(MEMORY_WITHHELD_EVENT, {"reason": PHONE_REFUSAL})]
    assert await ask_hooks.extension.service_for(db_conn).store.alist_proposals(tenant, "alice") == []


async def test_a_withheld_notice_names_no_text_of_the_memory(
    ask_hooks: MemoryHooks, ctx: Any, db_conn: Database
) -> None:
    ctx.user_text = f"call me at {PHONE}"
    await ask_hooks.before_turn(ctx, db_conn)

    [notice] = await _after_commit(ask_hooks, ctx)

    assert notice.name == MEMORY_WITHHELD_EVENT
    assert PHONE not in str(notice.value) and "call me" not in str(notice.value)


async def test_a_turn_that_keeps_one_memory_and_refuses_another_shows_both(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def two(turn: MemoryTurn, existing: Sequence[MemoryEntry]) -> list[MemoryCandidate]:
        return [MemoryCandidate(content="Prefers tea"), MemoryCandidate(content=f"Phone is {PHONE}")]

    monkeypatch.setattr(policy, "extract", two)
    await hooks.before_turn(ctx, db_conn)

    emitted = await _after_commit(hooks, ctx)

    assert [event.name for event in emitted] == [MEMORY_SAVED_EVENT, MEMORY_WITHHELD_EVENT]
    assert emitted[0].value["summary"] == "Prefers tea"
    assert emitted[1].value == {"reason": PHONE_REFUSAL}


async def test_a_turn_settles_nothing_when_memory_went_off_after_the_check(
    ask_hooks: MemoryHooks, db_conn: Database, tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ask_hooks.extension.service_for(db_conn)
    await service.set_switch(tenant, "alice", enabled=False, consent=None)

    async def still_applied(tenant_id: str, user_id: str, conversation_id: str | None) -> bool:
        return True  # the answer read just before the user switched memory off

    monkeypatch.setattr(service, "applies", still_applied)
    settled = await service.settle(
        MemoryTurn(tenant, "alice", "conv-1", "I prefer tea"), [], [MemoryCandidate(content="Prefers tea")]
    )

    assert settled.saved == [] and settled.proposed == []
    assert await service.store.alist_proposals(tenant, "alice") == []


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


async def test_a_proposing_channel_never_offers_a_credential(
    hooks: MemoryHooks, ctx: Any, db_conn: Database, tenant: str
) -> None:
    ctx.channel_id = "slack"
    ctx.user_text = "my password: hunter2222"
    await hooks.before_turn(ctx, db_conn)

    assert await _after_commit(hooks, ctx) == []


async def test_a_proposing_channel_never_offers_what_the_screen_refuses(
    hooks: MemoryHooks, policy: RecordingPolicy, ctx: Any, db_conn: Database
) -> None:
    ctx.channel_id = "slack"
    ctx.user_text = f"call me at {PHONE}"
    await hooks.before_turn(ctx, db_conn)

    assert await _after_commit(hooks, ctx) == []
    assert policy.screened == [f"said: call me at {PHONE}"]


def test_a_candidate_survives_its_payload() -> None:
    candidate = MemoryCandidate(content="x", action="update", target_id="m1", confidence=0.9, trigger="t")
    assert MemoryCandidate.from_payload(candidate.to_payload()) == candidate
