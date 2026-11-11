"""A conversation may name its parent, and the sidebar nests it (ADR 0261).

The parent is kept once, on the insert that creates the conversation, and only when it names the
same owner's live conversation; anything else is dropped, never refused. Erasing a parent leaves its
children by default and offers them as dependents; erasing a child removes its link.
"""

from __future__ import annotations

from rb2.core.store import AguiStore
from rb2.history.retention import (
    CHILD_DEPENDENT_KIND,
    child_conversations,
    erase_conversation,
    find_dependents,
)
from rb2.history.stores.base import accepted_parent
from rb2.history.tables import CONVERSATIONS, CONVERSATIONS_BY_PARENT

FINDERS = {"@core/children": child_conversations}


def _start(db, tenant, conversation_id, *, owner="u1", parent=None):
    store = AguiStore(db)
    with store.turn(tenant, conversation_id, owner_user_id=owner, parent_conversation_id=parent):
        pass


def _row(db, tenant, conversation_id):
    with db.read() as view:
        return view.get(CONVERSATIONS, (tenant, conversation_id))


def test_a_child_keeps_its_parent(db_conn, tenant):
    _start(db_conn, tenant, "home")
    _start(db_conn, tenant, "dive", parent="home")
    assert _row(db_conn, tenant, "dive")["parent_conversation_id"] == "home"
    assert _row(db_conn, tenant, "home")["parent_conversation_id"] is None
    with db_conn.read() as view:
        assert [key[2] for key, _ in view.prefix(CONVERSATIONS_BY_PARENT, tenant, "home")] == ["dive"]


def test_the_parent_is_set_on_the_insert_only(db_conn, tenant):
    _start(db_conn, tenant, "home")
    _start(db_conn, tenant, "other")
    _start(db_conn, tenant, "dive", parent="home")
    _start(db_conn, tenant, "dive", parent="other")
    assert _row(db_conn, tenant, "dive")["parent_conversation_id"] == "home"


def test_a_parent_that_is_not_the_writers_own_live_conversation_is_dropped(db_conn, tenant):
    _start(db_conn, tenant, "theirs", owner="u2")
    _start(db_conn, tenant, "mine")
    erase_conversation(db_conn, tenant, "mine")
    _start(db_conn, tenant, "a", parent="theirs")
    _start(db_conn, tenant, "b", parent="mine")
    _start(db_conn, tenant, "c", parent="missing")
    _start(db_conn, tenant, "d", parent="d")
    for conversation_id in "abcd":
        assert _row(db_conn, tenant, conversation_id)["parent_conversation_id"] is None
    with db_conn.read() as view:
        assert accepted_parent(view, tenant, "e", 42, "u1") is None
        assert view.prefix(CONVERSATIONS_BY_PARENT, tenant) == []


def test_erasing_a_parent_offers_its_children_and_leaves_them_by_default(db_conn, tenant):
    _start(db_conn, tenant, "home")
    _start(db_conn, tenant, "dive", parent="home")
    with db_conn.read() as view:
        found = find_dependents(view, tenant, "home", FINDERS)
    assert [(d.conversation_id, d.kind) for d in found] == [("dive", CHILD_DEPENDENT_KIND)]
    # A plain delete takes nothing along: the child stays, its parent now a gravestone.
    erase_conversation(db_conn, tenant, "home")
    assert _row(db_conn, tenant, "dive")["status"] != "deleted"


def test_an_owner_who_opts_in_erases_the_children_too(db_conn, tenant):
    _start(db_conn, tenant, "home")
    _start(db_conn, tenant, "dive", parent="home")
    erase_conversation(db_conn, tenant, "home", dependent_finders=FINDERS)
    assert _row(db_conn, tenant, "dive")["status"] == "deleted"


def test_erasing_a_child_removes_its_link(db_conn, tenant):
    _start(db_conn, tenant, "home")
    _start(db_conn, tenant, "dive", parent="home")
    erase_conversation(db_conn, tenant, "dive")
    assert _row(db_conn, tenant, "dive")["parent_conversation_id"] is None
    with db_conn.read() as view:
        assert view.prefix(CONVERSATIONS_BY_PARENT, tenant, "home") == []
        assert find_dependents(view, tenant, "home", FINDERS) == []
