"""The Slack channel's storage: a thread is one conversation (idempotently), the retry guard is
first-come, the erase hooks reach a thread through its index, and a thread row names its tenant
where the replication envelope can see it (ADR 0033)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from rb2.core.schemas import installed_schemas
from rb2.db import Database, apply_schemas
from rb2.history.replication import install
from rb2.history.tables import REPLICATION_OUTBOX
from rb2.slack.store import (
    EXTENSION_ID,
    MESSAGES_SEEN,
    SCHEMA,
    SLACK,
    THREADS,
    THREADS_BY_CONVERSATION,
    ThreadStore,
    erase_conversation,
    erase_tenant,
)


def _ids() -> tuple[str, str, str]:
    tag = uuid.uuid4().hex[:8]
    return f"T-{tag}", f"C-{tag}", f"tenant-{tag}"


async def test_first_sight_is_first_come(db_conn):
    store = ThreadStore(db_conn)
    team, channel, _ = _ids()
    assert await store.first_sight(team, channel, "1.0") is True
    assert await store.first_sight(team, channel, "1.0") is False
    assert await store.first_sight(team, channel, "2.0") is True


async def test_a_thread_is_one_conversation_however_many_times_it_is_asked_for(db_conn):
    store = ThreadStore(db_conn)
    team, channel, tenant = _ids()
    assert await store.get_thread(team, channel, "1.0") is None

    thread, created = await store.get_or_create_thread(team, channel, "1.0", tenant_id=tenant, owner_user_id="alice")
    again, created_again = await store.get_or_create_thread(team, channel, "1.0", tenant_id=tenant, owner_user_id="bob")
    assert created and not created_again
    assert again == thread  # the second person joins Alice's conversation; nothing is re-owned
    assert (thread.tenant_id, thread.owner_user_id) == (tenant, "alice")
    assert await store.get_thread(team, channel, "1.0") == thread
    with db_conn.read() as view:
        assert view.get(THREADS_BY_CONVERSATION, (tenant, thread.conversation_id)) == {
            "team_id": team,
            "channel_id": channel,
            "thread_ts": "1.0",
        }


async def test_erase_reaches_the_thread_through_its_index(db_conn):
    store = ThreadStore(db_conn)
    team, channel, tenant = _ids()
    one, _ = await store.get_or_create_thread(team, channel, "1.0", tenant_id=tenant, owner_user_id="alice")
    two, _ = await store.get_or_create_thread(team, channel, "2.0", tenant_id=tenant, owner_user_id="alice")

    with db_conn.write_sync(SLACK.module_id, replicate=False) as txn:
        counts = erase_conversation(txn, tenant, one.conversation_id)
    assert counts == {THREADS.name: 1, THREADS_BY_CONVERSATION.name: 1}
    assert await store.get_thread(team, channel, "1.0") is None
    assert await store.get_thread(team, channel, "2.0") == two

    with db_conn.write_sync(SLACK.module_id, replicate=False) as txn:
        assert erase_conversation(txn, tenant, "never-mapped") == {THREADS.name: 0, THREADS_BY_CONVERSATION.name: 0}
        counts = erase_tenant(txn, tenant)
    assert counts == {
        THREADS.name: 1,
        THREADS_BY_CONVERSATION.name: 1,
        "locations": 0,
        "location_claims": 0,
        "private_shares": 0,
        "personal_access": 0,
    }
    assert await store.get_thread(team, channel, "2.0") is None


async def test_sweep_forgets_only_old_seen_rows(db_conn):
    store = ThreadStore(db_conn)
    team, channel, _ = _ids()
    await store.first_sight(team, channel, "1.0")
    assert await store.sweep_seen(older_than=timedelta(days=1)) == 0
    assert await store.sweep_seen(older_than=timedelta(seconds=0)) >= 1
    with db_conn.read() as view:
        assert view.get(MESSAGES_SEEN, (team, channel, "1.0")) is None


async def test_a_thread_row_names_its_tenant_on_the_envelope_and_in_the_value(tmp_path):
    """The key is Slack's, not tenant-led, so the aggregate must find the tenant in the value and the
    outbox envelope must carry the scope the writer named (``tests/test_extension_write_scope.py``)."""
    db = Database.open(tmp_path / "slack-scope.redb")
    # The channel has no entry point (ADR 0168), so its schema is applied the way a server that added
    # it applies it: named, beside core's.
    apply_schemas(db, {**installed_schemas({}), EXTENSION_ID: SCHEMA})
    install(db)
    team, channel, tenant = _ids()
    thread, _ = await ThreadStore(db).get_or_create_thread(
        team, channel, "1.0", tenant_id=tenant, owner_user_id="alice"
    )

    with db.read() as view:
        outbox = [row for _key, row in view.prefix(REPLICATION_OUTBOX)]
    envelopes = [row for row in outbox if any(r["table"] == THREADS.full for r in row["rows"])]
    indexed = [row for row in outbox if any(r["table"] == THREADS_BY_CONVERSATION.full for r in row["rows"])]
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["kind"] == "change"
    assert (envelope["tenant"], envelope["conversation_id"]) == (tenant, thread.conversation_id)
    (row,) = [r for r in envelope["rows"] if r["table"] == THREADS.full]
    assert row["key"] == [team, channel, "1.0"]
    assert row["value"]["tenant_id"] == tenant  # what the aggregate resolves the scope from
    assert indexed == []  # the index does not replicate


async def test_concurrent_deliveries_of_one_message_yield_exactly_one_first_sight(db_conn):
    """The guard checks and writes in one transaction, so however many deliveries race, one wins."""
    store = ThreadStore(db_conn)
    team, channel, _ = _ids()
    outcomes = await asyncio.gather(*(store.first_sight(team, channel, "7.0") for _ in range(8)))
    assert outcomes.count(True) == 1 and outcomes.count(False) == 7


async def test_always_allow_is_per_person_and_dropped_on_ask_every_time_and_tenant_erase(db_conn):
    store = ThreadStore(db_conn)
    _team, _channel, tenant = _ids()
    assert not await store.always_allows(tenant, "alice")
    await store.set_always_allow(tenant, "alice", allow=True)
    assert await store.always_allows(tenant, "alice") and not await store.always_allows(tenant, "bob")
    await store.set_always_allow(tenant, "alice", allow=False)
    assert not await store.always_allows(tenant, "alice")
    await store.set_always_allow(tenant, "alice", allow=True)
    with db_conn.write_sync(SLACK.module_id, replicate=False) as txn:
        assert erase_tenant(txn, tenant)["personal_access"] == 1
    assert not await store.always_allows(tenant, "alice")
