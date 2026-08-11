"""Per-user settings storage (@nb/task/0073).

The storage decision under test is the *scope*: these rows belong to a user, not a conversation.
That is what reproduces ragbits v1, where the values lived in the browser and were resent on every
request — so they follow the user across conversations, and a conversation's erasure leaves them
alone.
"""

from __future__ import annotations

import pytest
from rb2.history.retention import erase_conversation
from rb2.serve.store import AguiStore
from rb2.settings.store import SettingsStore, load_values


@pytest.fixture
def store(db_conn):
    return SettingsStore(db_conn)


async def test_a_user_with_no_saved_answers_reads_empty(store, tenant):
    assert await store.aload(tenant, "alice") == {}


async def test_answers_round_trip(store, tenant):
    await store.asave(tenant, "alice", {"extended_reasoning": True, "style": "detailed"})

    assert await store.aload(tenant, "alice") == {"extended_reasoning": True, "style": "detailed"}


async def test_saving_replaces_rather_than_merges(store, tenant):
    """The panel submits the whole form, so a merge would make a cleared field indistinguishable
    from an omitted one — there would be no way to unset anything."""
    await store.asave(tenant, "alice", {"extended_reasoning": True, "style": "detailed"})
    await store.asave(tenant, "alice", {"style": "concise"})

    assert await store.aload(tenant, "alice") == {"style": "concise"}


async def test_two_users_do_not_see_each_others_answers(store, tenant):
    await store.asave(tenant, "alice", {"style": "detailed"})
    await store.asave(tenant, "bob", {"style": "concise"})

    assert await store.aload(tenant, "alice") == {"style": "detailed"}
    assert await store.aload(tenant, "bob") == {"style": "concise"}


async def test_the_same_user_id_in_two_tenants_is_two_rows(store, tenant, tenant2):
    await store.asave(tenant, "alice", {"style": "detailed"})

    assert await store.aload(tenant2, "alice") == {}


async def test_the_key_carries_no_conversation(store, db_conn, tenant):
    """There is no conversation in the key at all — that IS the feature: one set of answers, every
    conversation."""
    await store.asave(tenant, "alice", {"style": "detailed"})

    with db_conn.read() as view:
        assert load_values(view, tenant, "alice") == {"style": "detailed"}


async def test_erasing_a_conversation_leaves_the_users_settings_alone(store, db_conn, tenant):
    """A preference is not conversation content. This extension deliberately ships no `on_erase`,
    and this is the assertion that says so out loud."""
    conversations = AguiStore(db_conn, sdk="pydantic_ai")
    with conversations.turn(tenant, "conv-1", owner_user_id="alice"):
        conversations.append_events(tenant, "conv-1", 0, "r-0", [{"type": "RUN_STARTED"}])
    await store.asave(tenant, "alice", {"style": "detailed"})

    erase_conversation(db_conn, tenant, "conv-1")

    assert await store.aload(tenant, "alice") == {"style": "detailed"}
