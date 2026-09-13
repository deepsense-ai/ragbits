"""The memory store: owner-keyed rows, encrypted text, the two switches, eviction and erasure.

The storage decisions under test: a row is reachable only through its owner's key; the text
never touches the file as plaintext; a conversation's erasure keeps the corpus; a tenant's
erasure sweeps it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from rb2.core.store import AguiStore
from rb2.history.retention import erase_conversation
from rb2.memory import FernetMemoryCipher, MemoryCipherError, MemoryLayer, MemoryProvenance, MemoryStore, MemoryType
from rb2.memory.store import ENTRIES, erase_tenant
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

    with db_conn.write_sync("memory") as txn:
        counts = erase_tenant(txn, tenant)
        assert memory_on_erase(txn, tenant, "nothing") == {"conversation_switch": 0}

    assert counts["entries"] == 1 and counts["user_switch"] == 1
    assert await store.alist(tenant, "alice") == []
    assert len(await store.alist(tenant2, "alice")) == 1
