"""The memory store: owner-keyed rows, encrypted text, the two switches, eviction and erasure.

The storage decisions under test: a row is reachable only through its owner's key; the text
never touches the file as plaintext; a conversation's erasure keeps the corpus; a tenant's
erasure sweeps it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from rb2.core.store import AguiStore
from rb2.history.retention import erase_conversation
from rb2.history.tables import now_utc
from rb2.memory import (
    ConsentMode,
    FernetMemoryCipher,
    MemoryCandidate,
    MemoryCipherError,
    MemoryLayer,
    MemoryProposalBusy,
    MemoryProvenance,
    MemoryStore,
    MemoryType,
    MemoryWithheld,
)
from rb2.memory.store import (
    CLAIM_LEASE,
    ENTRIES,
    PROPOSALS,
    PROPOSALS_BY_CONVERSATION,
    USER_SWITCH,
    erase_tenant,
)
from rb2.memory.store import erase_conversation as memory_on_erase

KEY = Fernet.generate_key().decode()


@pytest.fixture
def store(db_conn):
    return MemoryStore(db_conn, FernetMemoryCipher(KEY))


async def _note(store, tenant, user, content, **kw):
    return await store.acreate(
        tenant,
        user,
        content=content,
        memory_type=kw.pop("memory_type", MemoryType.FACT),
        layer=kw.pop("layer", MemoryLayer.EXPLICIT),
        provenance=kw.pop("provenance", MemoryProvenance.USER_EDIT),
        **kw,
    )


async def test_an_entry_round_trips_and_is_ciphertext_on_disk(store, db_conn, tenant):
    entry = await _note(store, tenant, "alice", "Prefers bullet points over prose.")

    assert (await store.aget(tenant, "alice", entry.id)).content == "Prefers bullet points over prose."
    with db_conn.read() as view:
        raw = view.get(ENTRIES, (tenant, "alice", entry.id))
    assert isinstance(raw["content"], bytes)
    assert b"bullet points" not in raw["content"]


async def test_import_preserves_history_and_never_overwrites_live_edits(store, db_conn, tenant):
    template = await _note(store, tenant, "alice", "template")
    historical_time = datetime(2020, 1, 2, tzinfo=timezone.utc)
    entry = replace(
        template,
        id="historical-id",
        content="  historical memory\n",
        use_count=12,
        reinforce_count=4,
        last_reinforced_at=historical_time,
        last_used_at=historical_time,
        valid_from=historical_time,
        valid_until=datetime(2030, 1, 1, tzinfo=timezone.utc),
        created_at=historical_time,
        updated_at=historical_time,
        source_conversation_id="old-chat",
    )
    assert await db_conn.awrite(lambda txn: store.import_entry_in(txn, entry), "memory")
    assert await store.aget(tenant, "alice", entry.id) == entry
    assert await store.aget(tenant, "bob", entry.id) is None
    with db_conn.read() as view:
        assert b"historical memory" not in view.get(ENTRIES, (tenant, "alice", entry.id))["content"]

    await store.aupdate(tenant, "alice", entry.id, content="edited by owner")
    assert not await db_conn.awrite(lambda txn: store.import_entry_in(txn, entry), "memory")
    assert (await store.aget(tenant, "alice", entry.id)).content == "edited by owner"


async def test_import_rolls_back_with_callers_transaction(store, db_conn, tenant):
    template = await _note(store, tenant, "alice", "template")
    entry = replace(template, id="rollback-id")

    def import_then_fail(txn):
        store.import_entry_in(txn, entry)
        raise ValueError("migration failed")

    with pytest.raises(ValueError, match="migration failed"):
        await db_conn.awrite(import_then_fail, "memory")
    assert await store.aget(tenant, "alice", entry.id) is None


async def test_the_store_keeps_no_credential_through_any_write(store, tenant):
    with pytest.raises(MemoryWithheld):
        await _note(store, tenant, "alice", "my password: hunter2222")
    entry = await _note(store, tenant, "alice", "Likes tea")
    with pytest.raises(MemoryWithheld):
        await store.aupdate(tenant, "alice", entry.id, content="My token is ghp_" + "aB3" * 12)
    with pytest.raises(MemoryWithheld):
        await _propose(store, tenant, "alice", "conv-p", "Bot token xoxb-1234567890-abcdefghij")

    assert [kept.content for kept in await store.alist(tenant, "alice")] == ["Likes tea"]
    assert await store.alist_proposals(tenant, "alice") == []


async def test_an_import_refuses_a_credential_and_leaves_the_callers_transaction_to_decide(store, db_conn, tenant):
    template = await _note(store, tenant, "alice", "template")
    secret = replace(template, id="secret-id", content="The database is postgres://app:hunter22@db.internal/prod")
    kept = replace(template, id="kept-id", content="Prefers tables")

    def import_both(txn):
        skipped = []
        for entry in (secret, kept):
            try:
                store.import_entry_in(txn, entry)
            except MemoryWithheld:
                skipped.append(entry.id)
        return skipped

    assert await db_conn.awrite(import_both, "memory") == ["secret-id"]
    assert await store.aget(tenant, "alice", "secret-id") is None
    assert (await store.aget(tenant, "alice", "kept-id")).content == "Prefers tables"


async def test_a_row_is_unreadable_under_another_key_or_another_owner(store, db_conn, tenant):
    entry = await _note(store, tenant, "alice", "secret")

    other = MemoryStore(db_conn, FernetMemoryCipher(Fernet.generate_key().decode()))
    with pytest.raises(MemoryCipherError):
        await other.aget(tenant, "alice", entry.id)
    # A ciphertext copied into another user's row does not decrypt under that user's scope.
    with db_conn.read() as view:
        raw = view.get(ENTRIES, (tenant, "alice", entry.id))
    with pytest.raises(MemoryCipherError):
        store.cipher.decrypt(raw["content"], tenant_id=tenant, user_id="bob")


async def test_an_entry_id_reaches_only_its_owners_row(store, tenant, tenant2):
    entry = await _note(store, tenant, "alice", "mine")

    assert await store.aget(tenant, "bob", entry.id) is None
    assert await store.aget(tenant2, "alice", entry.id) is None
    assert await store.adelete(tenant, "bob", entry.id) is False
    assert await store.aupdate(tenant, "bob", entry.id, content="stolen") is None
    assert await store.alist(tenant, "bob") == []
    assert [e.id for e in await store.alist(tenant, "alice")] == [entry.id]


async def test_rewritten_text_reauthors_but_a_priority_change_does_not(store, tenant):
    entry = await _note(
        store, tenant, "alice", "inferred", layer=MemoryLayer.INFERRED, provenance=MemoryProvenance.USER_TURN
    )

    bumped = await store.aupdate(tenant, "alice", entry.id, confidence=0.4, reauthor=True)
    assert bumped.provenance is MemoryProvenance.USER_TURN and bumped.confidence == 0.4

    rewritten = await store.aupdate(tenant, "alice", entry.id, content="my words", reauthor=True)
    assert rewritten.provenance is MemoryProvenance.USER_EDIT and rewritten.layer is MemoryLayer.EXPLICIT


async def test_a_new_type_restarts_the_lifetime_and_keeps_the_learned_date_and_the_author(store, tenant):
    old = now_utc() - timedelta(days=60)
    entry = await _note(
        store, tenant, "alice", "inferred", layer=MemoryLayer.INFERRED, provenance=MemoryProvenance.USER_TURN, now=old
    )

    edited = await store.aupdate(tenant, "alice", entry.id, content="still inferred", memory_type=MemoryType.FACT)
    assert edited.expires_at is None

    retyped = await store.aupdate(tenant, "alice", entry.id, memory_type=MemoryType.NOTE, reauthor=True)
    assert retyped.type is MemoryType.NOTE and retyped.valid_from == old
    assert retyped.expires_at > now_utc() + timedelta(days=29)
    assert retyped.provenance is MemoryProvenance.USER_TURN and retyped.layer is MemoryLayer.INFERRED

    kept = await store.aupdate(tenant, "alice", entry.id, memory_type=MemoryType.PREFERENCE)
    assert kept.expires_at is None


async def test_an_entry_is_private_until_shared_and_an_old_row_reads_as_private(store, db_conn, tenant):
    entry = await _note(store, tenant, "alice", "private")
    assert entry.shareable is False

    shared = await store.aupdate(tenant, "alice", entry.id, shareable=True)
    assert shared.shareable is True and shared.provenance is entry.provenance
    assert (await store.aupdate(tenant, "alice", entry.id, content="my own words", reauthor=True)).shareable is True
    assert (await store.aupdate(tenant, "alice", entry.id, content="found by a turn")).shareable is False

    with db_conn.write_sync("memory") as txn:
        row = txn.get(ENTRIES, (tenant, "alice", entry.id))
        del row["shareable"]
        txn.put(ENTRIES, (tenant, "alice", entry.id), row)
    assert (await store.aget(tenant, "alice", entry.id)).shareable is False


async def test_an_update_that_keeps_the_text_keeps_the_sharing_and_the_author(store, tenant):
    entry = await _note(
        store,
        tenant,
        "alice",
        "Leads the Atlas project",
        layer=MemoryLayer.INFERRED,
        provenance=MemoryProvenance.USER_TURN,
    )
    await store.aupdate(tenant, "alice", entry.id, shareable=True)

    recategorized = await store.aupdate(
        tenant, "alice", entry.id, content="Leads the Atlas project", memory_type=MemoryType.DECISION
    )
    resaved = await store.aupdate(tenant, "alice", entry.id, content="Leads the Atlas project", reauthor=True)

    assert recategorized.shareable is True and recategorized.type is MemoryType.DECISION
    assert resaved.shareable is True and resaved.provenance is MemoryProvenance.USER_TURN


async def test_reinforce_and_use_counters(store, db_conn, tenant):
    entry = await _note(store, tenant, "alice", "x")
    await store.areinforce(tenant, "alice", entry.id)
    await db_conn.awrite(lambda txn: store.record_use_in(txn, tenant, "alice", [entry.id, "ghost"]), "memory")

    after = await store.aget(tenant, "alice", entry.id)
    assert after.reinforce_count == 1 and after.last_reinforced_at is not None
    assert after.use_count == 1


async def test_eviction_drops_the_least_reinforced_then_oldest(store, tenant):
    first = await _note(store, tenant, "alice", "first")
    second = await _note(store, tenant, "alice", "second")
    third = await _note(store, tenant, "alice", "third")
    await store.areinforce(tenant, "alice", first.id)

    assert await store.aevict_to_cap(tenant, "alice", 2) == 1
    assert {e.id for e in await store.alist(tenant, "alice")} == {first.id, third.id}
    assert second.id not in {e.id for e in await store.alist(tenant, "alice")}


async def test_the_user_switch_defaults_on_and_stops_both_directions(store, tenant):
    assert await store.aenabled_for(tenant, "alice", "c1") is True
    await store.aset_user_enabled(tenant, "alice", False)
    assert await store.auser_enabled(tenant, "alice") is False
    assert await store.aenabled_for(tenant, "alice", None) is False
    assert await store.aenabled_for(tenant, "bob", None) is True


async def test_the_conversation_switch_is_owner_scoped(store, db_conn, tenant):
    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "conv-a", user_id="alice")

    assert await store.aset_conversation_disabled(tenant, "bob", "conv-a", True, allow_null_owner=False) is False
    assert await store.aset_conversation_disabled(tenant, "alice", "conv-a", True, allow_null_owner=False) is True
    assert await store.aenabled_for(tenant, "alice", "conv-a") is False
    # A brand-new conversation (no registry row yet) still takes the switch: the row lands with
    # the first turn, and the user may switch memory off before sending it.
    assert await store.aset_conversation_disabled(tenant, "alice", "conv-new", True, allow_null_owner=False) is True
    assert await store.aconversation_disabled(tenant, "alice", "conv-new") is True
    # ...but only its own user's stamp counts on the turn path.
    assert await store.aenabled_for(tenant, "bob", "conv-new") is True


async def test_erasing_a_conversation_keeps_the_corpus_and_drops_its_switch(store, db_conn, tenant):
    conversations = AguiStore(db_conn, sdk="stub")
    with conversations.turn(tenant, "conv-e", owner_user_id="alice"):
        conversations.append_events(tenant, "conv-e", 0, "r-0", [{"type": "RUN_STARTED"}])
    entry = await _note(store, tenant, "alice", "kept", source_conversation_id="conv-e")
    await store.aset_conversation_disabled(tenant, "alice", "conv-e", True, allow_null_owner=False)

    erase_conversation(db_conn, tenant, "conv-e", extension_erasers={"memory": memory_on_erase})

    assert (await store.aget(tenant, "alice", entry.id)).content == "kept"
    assert await store.aconversation_disabled(tenant, "alice", "conv-e") is False
    assert await store.alive_conversations(tenant, "alice", {"conv-e"}) == set()


async def test_erasing_a_tenant_sweeps_every_memory_table(store, db_conn, tenant, tenant2):
    await _note(store, tenant, "alice", "gone")
    await _note(store, tenant2, "alice", "stays")
    await store.aset_user_enabled(tenant, "alice", False)

    await _propose(store, tenant, "alice", "conv-p", "waiting")

    with db_conn.write_sync("memory") as txn:
        counts = erase_tenant(txn, tenant)
        assert memory_on_erase(txn, tenant, "nothing") == {"conversation_switch": 0, "proposals": 0}

    assert counts["entries"] == 1 and counts["user_switch"] == 1 and counts["proposals"] == 1
    assert counts["proposals_by_conversation"] == 1
    assert await store.alist_proposals(tenant, "alice") == []
    assert await store.alist(tenant, "alice") == []
    assert len(await store.alist(tenant2, "alice")) == 1


# --- the consent mode on the user switch (ADR 0191) -----------------------------------------------------


async def test_a_switch_row_without_a_consent_mode_reads_as_on_with_no_choice(store, db_conn, tenant):
    with db_conn.write_sync("memory") as txn:
        txn.put(USER_SWITCH, (tenant, "alice"), {"enabled": True, "updated_at": now_utc()})
        txn.put(USER_SWITCH, (tenant, "bob"), {"enabled": True, "consent": "someday", "updated_at": now_utc()})

    assert await store.auser_switch(tenant, "alice") == (True, None)
    assert await store.auser_switch(tenant, "bob") == (True, None)
    assert await store.auser_switch(tenant, "carol") == (True, None)


async def test_switching_off_and_on_keeps_the_chosen_consent_mode(store, tenant):
    await store.aset_user_switch(tenant, "alice", enabled=None, consent=ConsentMode.ASK)
    await store.aset_user_enabled(tenant, "alice", False)
    assert await store.auser_switch(tenant, "alice") == (False, ConsentMode.ASK)
    assert await store.aenabled_for(tenant, "alice", None) is False

    await store.aset_user_enabled(tenant, "alice", True)
    assert await store.auser_switch(tenant, "alice") == (True, ConsentMode.ASK)


async def test_a_consent_mode_chosen_while_off_keeps_memory_off(store, tenant):
    await store.aset_user_enabled(tenant, "alice", False)
    await store.aset_user_switch(tenant, "alice", enabled=None, consent=ConsentMode.AUTO)

    assert await store.auser_switch(tenant, "alice") == (False, ConsentMode.AUTO)


# --- proposals ---------------------------------------------------------------------------------------


async def _propose(store, tenant, user, conversation_id, content, *, max_pending=50):
    return (
        await store.aadd_proposals(
            tenant,
            user,
            conversation_id,
            [MemoryCandidate(content=content, type=MemoryType.PREFERENCE, confidence=0.8)],
            expires_at=now_utc() + timedelta(days=7),
            max_pending=max_pending,
        )
    )[0]


async def test_a_proposal_round_trips_and_is_ciphertext_on_disk(store, db_conn, tenant):
    proposal = await _propose(store, tenant, "alice", "conv-p", "Prefers tables over prose.")

    [listed] = await store.alist_proposals(tenant, "alice")
    assert listed.id == proposal.id and listed.conversation_id == "conv-p"
    assert listed.candidate == MemoryCandidate(
        content="Prefers tables over prose.", type=MemoryType.PREFERENCE, confidence=0.8
    )
    with db_conn.read() as view:
        raw = view.get(PROPOSALS, (tenant, "alice", proposal.id))
    assert isinstance(raw["content"], bytes) and b"tables" not in raw["content"]


async def test_a_proposal_is_reachable_only_by_its_owner_and_claimed_once(store, tenant, tenant2):
    proposal = await _propose(store, tenant, "alice", "conv-p", "mine")

    assert await store.alist_proposals(tenant, "bob") == []
    assert await store.alist_proposals(tenant2, "alice") == []
    assert await store.aclaim_proposal(tenant, "bob", proposal.id) is None
    assert await store.aclaim_proposal(tenant2, "alice", proposal.id) is None
    assert not await store.adrop_proposal(tenant, "bob", proposal.id)
    assert (await store.aclaim_proposal(tenant, "alice", proposal.id)).candidate.content == "mine"
    with pytest.raises(MemoryProposalBusy):
        await store.aclaim_proposal(tenant, "alice", proposal.id)


async def test_a_lapsed_proposal_is_neither_listed_nor_claimed_and_the_next_write_sweeps_it(store, db_conn, tenant):
    lapsed = await _propose(store, tenant, "alice", "conv-p", "old")
    with db_conn.write_sync("memory") as txn:
        row = txn.get(PROPOSALS, (tenant, "alice", lapsed.id))
        txn.put(PROPOSALS, (tenant, "alice", lapsed.id), {**row, "expires_at": now_utc() - timedelta(seconds=1)})

    assert await store.alist_proposals(tenant, "alice") == []
    assert await store.aclaim_proposal(tenant, "alice", lapsed.id) is None
    assert not await store.adrop_proposal(tenant, "alice", lapsed.id)

    await _propose(store, tenant, "alice", "conv-p", "new")
    with db_conn.read() as view:
        assert view.get(PROPOSALS, (tenant, "alice", lapsed.id)) is None
        assert view.get(PROPOSALS_BY_CONVERSATION, (tenant, "conv-p", lapsed.id)) is None


async def test_a_claimed_proposal_leaves_the_listing_until_it_is_released(store, tenant):
    proposal = await _propose(store, tenant, "alice", "conv-p", "mine")

    claim = await store.aclaim_proposal(tenant, "alice", proposal.id)
    assert await store.alist_proposals(tenant, "alice") == []

    await store.arelease_proposal(tenant, "alice", proposal.id, claim.claim_token)
    assert [p.id for p in await store.alist_proposals(tenant, "alice")] == [proposal.id]


async def test_a_claimed_proposal_refuses_a_dismissal(store, tenant):
    proposal = await _propose(store, tenant, "alice", "conv-p", "mine")
    await store.aclaim_proposal(tenant, "alice", proposal.id)

    with pytest.raises(MemoryProposalBusy):
        await store.adrop_proposal(tenant, "alice", proposal.id)


async def test_a_proposal_cleared_while_claimed_stays_cleared_after_the_release(store, db_conn, tenant):
    proposal = await _propose(store, tenant, "alice", "conv-p", "mine")
    await store.aclaim_proposal(tenant, "alice", proposal.id)

    await store.adelete_proposals(tenant, "alice")
    await store.arelease_proposal(tenant, "alice", proposal.id)

    assert await store.alist_proposals(tenant, "alice") == []
    with db_conn.read() as view:
        assert view.get(PROPOSALS, (tenant, "alice", proposal.id)) is None


async def test_the_cap_leaves_a_claimed_proposal_to_its_save(store, tenant):
    claimed = await _propose(store, tenant, "alice", "conv-p", "being saved", max_pending=1)
    claimed = await store.aclaim_proposal(tenant, "alice", claimed.id)

    await _propose(store, tenant, "alice", "conv-p", "newer", max_pending=1)
    await store.arelease_proposal(tenant, "alice", claimed.id, claimed.claim_token)

    assert claimed.id in {p.id for p in await store.alist_proposals(tenant, "alice")}


async def test_a_repeated_candidate_refreshes_the_waiting_proposal(store, tenant):
    first = await _propose(store, tenant, "alice", "conv-a", "Prefers  tables.")

    again = await _propose(store, tenant, "alice", "conv-a", "prefers tables.")

    [listed] = await store.alist_proposals(tenant, "alice")
    assert again.id == first.id == listed.id
    assert listed.expires_at >= first.expires_at


async def test_a_candidate_that_differs_only_in_punctuation_refreshes_the_waiting_proposal(store, tenant):
    first = await _propose(store, tenant, "alice", "conv-a", "Prefers tables")

    again = await _propose(store, tenant, "alice", "conv-a", "“Prefers tables!”")

    [listed] = await store.alist_proposals(tenant, "alice")
    assert again.id == first.id == listed.id


async def test_the_same_candidate_in_another_conversation_moves_the_waiting_proposal_there(store, tenant):
    first = await _propose(store, tenant, "alice", "conv-a", "Prefers tables.")

    again = await _propose(store, tenant, "alice", "conv-b", "prefers  tables.")

    [listed] = await store.alist_proposals(tenant, "alice")
    assert again.id == first.id == listed.id
    assert (listed.conversation_id, again.conversation_id) == ("conv-b", "conv-b")
    assert await store.alist_proposals(tenant, "alice", "conv-a") == []
    assert [p.id for p in await store.alist_proposals(tenant, "alice", "conv-b")] == [first.id]


async def test_a_candidate_repeated_across_conversations_never_floods_the_cap(store, tenant):
    kept = await _propose(store, tenant, "alice", "conv-0", "Works from Krakow", max_pending=50)
    for index in range(60):
        await _propose(store, tenant, "alice", f"conv-{index}", "Prefers tables.", max_pending=50)

    listed = await store.alist_proposals(tenant, "alice")
    assert [p.candidate.content for p in listed] == ["Works from Krakow", "Prefers tables."]
    assert listed[0].id == kept.id


async def test_a_repeat_while_the_proposal_is_being_saved_adds_no_second_one(store, tenant):
    first = await _propose(store, tenant, "alice", "conv-a", "Prefers tables.")
    claim = await store.aclaim_proposal(tenant, "alice", first.id)

    again = await _propose(store, tenant, "alice", "conv-b", "Prefers tables.")
    await store.arelease_proposal(tenant, "alice", first.id, claim.claim_token)

    [listed] = await store.alist_proposals(tenant, "alice")
    assert again.id == first.id == listed.id
    assert listed.conversation_id == "conv-b"


async def test_a_reinforce_passes_the_proposal_check_as_it_passes_the_services(store, tenant):
    entry = await _note(store, tenant, "alice", "Likes tea")

    held = await store.aadd_proposals(
        tenant,
        "alice",
        "conv-a",
        [MemoryCandidate(action="reinforce", target_id=entry.id), MemoryCandidate(content="Likes coffee")],
        expires_at=now_utc() + timedelta(days=7),
        max_pending=50,
    )

    assert [(proposal.candidate.action, proposal.candidate.content) for proposal in held] == [
        ("reinforce", ""),
        ("create", "Likes coffee"),
    ]


async def test_a_refreshed_proposal_takes_the_wording_and_type_found_last(store, tenant):
    await store.aadd_proposals(
        tenant,
        "alice",
        "conv-a",
        [MemoryCandidate(content="Works from Krakow", type=MemoryType.NOTE, confidence=0.7)],
        expires_at=now_utc() + timedelta(days=7),
        max_pending=50,
    )

    [again] = await store.aadd_proposals(
        tenant,
        "alice",
        "conv-b",
        [MemoryCandidate(content="works from KRAKOW", type=MemoryType.FACT, confidence=0.9)],
        expires_at=now_utc() + timedelta(days=7),
        max_pending=50,
    )

    [listed] = await store.alist_proposals(tenant, "alice")
    assert listed.candidate == again.candidate
    assert (listed.candidate.content, listed.candidate.type) == ("works from KRAKOW", MemoryType.FACT)


async def test_a_moved_proposal_follows_the_erasure_of_its_new_conversation(store, db_conn, tenant):
    conversations = AguiStore(db_conn, sdk="stub")
    for conversation_id in ("conv-a", "conv-b"):
        with conversations.turn(tenant, conversation_id, owner_user_id="alice"):
            conversations.append_events(tenant, conversation_id, 0, "r-0", [{"type": "RUN_STARTED"}])
    proposal = await _propose(store, tenant, "alice", "conv-a", "Prefers tables.")
    await _propose(store, tenant, "alice", "conv-b", "Prefers tables.")

    erase_conversation(db_conn, tenant, "conv-a", extension_erasers={"memory": memory_on_erase})
    assert [p.id for p in await store.alist_proposals(tenant, "alice")] == [proposal.id]

    erase_conversation(db_conn, tenant, "conv-b", extension_erasers={"memory": memory_on_erase})
    assert await store.alist_proposals(tenant, "alice") == []


async def test_a_claim_older_than_its_lease_reads_as_waiting_again(store, db_conn, tenant):
    proposal = await _propose(store, tenant, "alice", "conv-p", "mine")
    await store.aclaim_proposal(tenant, "alice", proposal.id)
    with db_conn.write_sync("memory") as txn:
        row = txn.get(PROPOSALS, (tenant, "alice", proposal.id))
        txn.put(PROPOSALS, (tenant, "alice", proposal.id), {**row, "claimed_at": now_utc() - CLAIM_LEASE})

    assert [p.id for p in await store.alist_proposals(tenant, "alice")] == [proposal.id]
    assert (await store.aclaim_proposal(tenant, "alice", proposal.id)).id == proposal.id


async def test_an_update_proposal_carries_the_text_it_would_replace(store, tenant):
    entry = await _note(store, tenant, "alice", "Likes tea")
    [proposal] = await store.aadd_proposals(
        tenant,
        "alice",
        "conv-p",
        [MemoryCandidate(content="Likes coffee", type=MemoryType.PREFERENCE, action="update", target_id=entry.id)],
        expires_at=now_utc() + timedelta(days=7),
        max_pending=50,
    )

    assert proposal.previous == "Likes tea"
    [listed] = await store.alist_proposals(tenant, "alice")
    assert listed.previous == "Likes tea"


async def test_proposals_beyond_the_cap_drop_the_oldest(store, tenant):
    for content in ("first", "second", "third"):
        await _propose(store, tenant, "alice", "conv-p", content, max_pending=2)

    assert [p.candidate.content for p in await store.alist_proposals(tenant, "alice")] == ["second", "third"]


async def test_proposals_list_per_conversation(store, tenant):
    await _propose(store, tenant, "alice", "conv-a", "from a")
    await _propose(store, tenant, "alice", "conv-b", "from b")

    assert [p.candidate.content for p in await store.alist_proposals(tenant, "alice", "conv-a")] == ["from a"]


async def test_erasing_a_conversation_drops_its_proposals_and_keeps_the_others(store, db_conn, tenant):
    conversations = AguiStore(db_conn, sdk="stub")
    with conversations.turn(tenant, "conv-x", owner_user_id="alice"):
        conversations.append_events(tenant, "conv-x", 0, "r-0", [{"type": "RUN_STARTED"}])
    await _propose(store, tenant, "alice", "conv-x", "erased with it")
    await _propose(store, tenant, "alice", "conv-y", "kept")

    erase_conversation(db_conn, tenant, "conv-x", extension_erasers={"memory": memory_on_erase})

    assert [p.candidate.content for p in await store.alist_proposals(tenant, "alice")] == ["kept"]


async def test_deleting_a_users_proposals_leaves_other_users_alone(store, tenant):
    await _propose(store, tenant, "alice", "conv-p", "alice's")
    await _propose(store, tenant, "bob", "conv-q", "bob's")

    assert await store.adelete_proposals(tenant, "alice") == 1
    assert await store.alist_proposals(tenant, "alice") == []
    assert len(await store.alist_proposals(tenant, "bob")) == 1


async def test_an_erased_conversation_takes_no_new_proposals(store, db_conn, tenant):
    conversations = AguiStore(db_conn, sdk="stub")
    with conversations.turn(tenant, "conv-z", owner_user_id="alice"):
        conversations.append_events(tenant, "conv-z", 0, "r-0", [{"type": "RUN_STARTED"}])
    erase_conversation(db_conn, tenant, "conv-z", extension_erasers={"memory": memory_on_erase})

    stored = await store.aadd_proposals(
        tenant,
        "alice",
        "conv-z",
        [MemoryCandidate(content="late")],
        expires_at=now_utc() + timedelta(days=7),
        max_pending=50,
    )

    assert stored == [] and await store.alist_proposals(tenant, "alice") == []


async def test_reclaimed_proposal_fences_old_attempt(store, db_conn, tenant):
    from rb2.memory.model import MemoryProposalGone, MemoryTurn
    from rb2.memory.policy import MemoryPolicy
    from rb2.memory.store import MEMORY_MODULE

    proposal = await _propose(store, tenant, "alice", "conv-p", "Likes tea")
    old = await store.aclaim_proposal(tenant, "alice", proposal.id)
    with db_conn.write_sync(MEMORY_MODULE.module_id, replicate=False) as txn:
        row = txn.get(PROPOSALS, (tenant, "alice", proposal.id))
        txn.put(PROPOSALS, (tenant, "alice", proposal.id), {**row, "claimed_at": now_utc() - CLAIM_LEASE * 2})
    new = await store.aclaim_proposal(tenant, "alice", proposal.id)
    await store.arelease_proposal(tenant, "alice", proposal.id, old.claim_token)
    await store.afinish_proposal(tenant, "alice", proposal.id, old.claim_token)
    policy = MemoryPolicy()
    turn = MemoryTurn(tenant, "alice", "conv-p", "")
    with pytest.raises(MemoryProposalGone):
        await policy.persist(store, turn, old.candidate, [], acceptance=old)
    await policy.persist(store, turn, new.candidate, [], acceptance=new)
    with pytest.raises(MemoryProposalGone):
        await policy.persist(store, turn, new.candidate, [], acceptance=new)
    assert len(await store.alist(tenant, "alice")) == 1


async def test_delete_all_invalidates_pending_memory_write(store, tenant):
    from rb2.memory.model import MemoryProposalGone, MemoryTurn
    from rb2.memory.policy import MemoryPolicy

    proposal = await _propose(store, tenant, "alice", "conv-p", "Likes tea")
    claim = await store.aclaim_proposal(tenant, "alice", proposal.id)
    await store.adelete_all(tenant, "alice")
    with pytest.raises(MemoryProposalGone):
        await MemoryPolicy().persist(
            store, MemoryTurn(tenant, "alice", "conv-p", ""), claim.candidate, [], acceptance=claim
        )
    assert await store.alist(tenant, "alice") == []
