"""Conversation search: literal matching over the prose of what the caller may read.

The access property under test is that search reaches exactly the conversations the sidebar
lists — owned ones, and ones shared with the caller through the shares extension — and never
one it would have to authorize itself.
"""

from __future__ import annotations

import json

import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import discover_extensions
from rb2.core.store import Permission
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel
from rb2.search import search
from rb2.search.search import (
    ConversationSearch,
    MessageMatch,
    first_match,
    make_snippet,
    normalize,
    query_terms,
    searchable_rows,
)
from rb2.shares.store import ConversationShareStore

_STAMP = MemoryStamp(sdk="stub", version="1")


class StubAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="The **SQL** plan ")
        yield TextMessageContentEvent(message_id="m1", delta="looks fine to me.")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"turn": 1}]).encode(), stamp=_STAMP)
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _run(thread_id: str, text: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


@pytest.fixture
def client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["search"] = search(conversation_limit=2, result_limit=1)
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions}
    )
    with TestClient(app) as test_client:
        yield test_client


# --- the matcher -----------------------------------------------------------------------------------


def test_searchable_rows_add_opted_in_sections_after_the_list_once_each():
    listing = {
        "conversations": [{"conversation_id": "a"}],
        "sections": [
            {"id": "hidden", "conversations": [{"conversation_id": "h"}]},
            {"id": "off", "searchable": "yes", "conversations": [{"conversation_id": "o"}]},
            {"id": "on", "searchable": True, "conversations": [{"conversation_id": "s"}, {"conversation_id": "a"}]},
        ],
    }
    assert [row["conversation_id"] for row in searchable_rows(listing)] == ["a", "s"]
    assert searchable_rows({}) == []


def test_normalize_strips_inline_markdown_and_maps_back():
    normalized, index_map = normalize("S**QL** plan")
    assert normalized == "sql plan"
    # The map points at the original characters, so a match cut from the original keeps its
    # markdown in between but not after the last matched letter.
    assert "S**QL** plan"[index_map[0] : index_map[2] + 1] == "S**QL"


def test_normalize_ignores_dashes_so_spelled_variants_meet():
    assert normalize("SHA-256 and Start–Parse—End")[0] == "sha256 and startparseend"


@pytest.mark.parametrize(
    ("query", "terms"),
    [("  Python   release ", ["python", "release"]), ("sha-256", ["sha256"]), (" *** ", [])],
)
def test_query_terms_are_the_normalized_words(query, terms):
    assert query_terms(query) == terms


def test_snippets_are_trimmed_to_whole_words_and_marked():
    content = "lorem " * 20 + "needle " + "ipsum " * 50
    start = content.index("needle")
    snippet = make_snippet(content, start, 6)
    assert snippet.startswith("… lorem") and snippet.endswith("ipsum …") and "needle" in snippet


def test_first_match_reassembles_deltas_and_ignores_tool_events():
    rows = [
        ((None, None, 0), {"turn_index": 0, "event": {"type": "TOOL_CALL_ARGS", "delta": "needle"}}),
        (
            (None, None, 1),
            {
                "turn_index": 0,
                "event": {
                    "type": "CUSTOM",
                    "name": "ragbits.user_message",
                    "value": {"message_id": "u", "content": "hi"},
                },
            },
        ),
        (
            (None, None, 2),
            {"turn_index": 0, "event": {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "nee"}},
        ),
        (
            (None, None, 3),
            {"turn_index": 0, "event": {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "dle!"}},
        ),
    ]
    match = first_match(rows, ["needle"])
    assert (match.role, match.message_id, match.snippet) == ("assistant", "m", "needle!")
    assert first_match(rows[:1], ["needle"]) is None


def test_snippets_cut_at_newlines_too():
    content = "lorem\n" * 20 + "needle\n" + "ipsum\n" * 50
    snippet = make_snippet(content, content.index("needle"), 6)
    assert snippet.startswith("… lorem") and snippet.endswith("ipsum …")


@pytest.mark.parametrize(
    ("role", "author_user_id", "author_name", "summary", "expected"),
    [
        ("assistant", None, None, {"owned": False, "shared_by": "Bob"}, (False, None)),
        ("user", None, None, {"owned": True}, (True, None)),
        ("user", None, None, {"owned": False, "shared_by": "Bob"}, (False, "Bob")),
        ("user", "alice", "Alice", {"owned": True}, (True, None)),
        ("user", "carol", "Carol", {"owned": True}, (False, "Carol")),
    ],
)
def test_a_hit_says_whether_the_caller_wrote_it(role, author_user_id, author_name, summary, expected):
    match = MessageMatch(role, "m", "text", None, author_user_id, author_name)
    author = ConversationSearch._author(match, summary, "alice")
    assert (author["by_caller"], author["author_name"]) == expected


def test_first_match_needs_every_term_in_one_message_in_any_order():
    rows = [
        (
            (None, None, i),
            {"turn_index": 0, "event": {"type": "TEXT_MESSAGE_CONTENT", "messageId": f"m{i}", "delta": text}},
        )
        for i, text in enumerate(["the latest release", "Python 3.14 release notes"])
    ]
    assert first_match(rows, ["release", "python"]).message_id == "m1"
    assert first_match(rows, ["latest", "python"]) is None


# --- the route --------------------------------------------------------------------------------------


def test_search_finds_owned_conversations_by_prose_and_is_announced(client):
    client.post("/agui", json=_run("conv-1", "Please review my Warsaw query"))

    hits = client.get("/api/search", params={"q": "plan sql"}).json()["results"]
    assert [h["conversation_id"] for h in hits] == ["conv-1"]
    assert hits[0]["role"] == "assistant" and "**SQL** plan" in hits[0]["snippet"] and hits[0]["owned"] is True
    assert hits[0]["message_id"] == "m1" and hits[0]["by_caller"] is False

    user_hit = client.get("/api/search", params={"q": "WARSAW"}).json()["results"][0]
    assert user_hit["role"] == "user" and user_hit["title"] is not None and user_hit["by_caller"] is True
    assert client.get("/api/search", params={"q": "nothing here"}).json()["results"] == []
    config = client.get("/api/config").json()
    assert config["features"]["search"] == {"enabled": True, "conversation_limit": 2, "result_limit": 1}
    assert "search" in config["ui"]["plugins"]


def test_search_never_reaches_another_users_conversation(client, monkeypatch):
    client.post("/agui", json=_run("conv-alice", "Warsaw"))
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert client.get("/api/search", params={"q": "warsaw"}).json()["results"] == []


def test_search_reaches_a_conversation_shared_with_the_caller(db_conn, tenant, monkeypatch):
    """Sharing is off for the anonymous dev principal (there is no real person to share with), so
    the recipient is a real principal: what the shares hook appends to the listing, search scans."""
    from rb2.serve.identity import Principal, get_principal

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={"web": WebChannel().extension(), **discover_extensions()},
    )
    with TestClient(app) as client:
        client.post("/agui", json=_run("conv-shared", "Warsaw"))
        assert ConversationShareStore(db_conn).create_share(tenant, "conv-shared", "bob", "alice", Permission.READ)

        app.dependency_overrides[get_principal] = lambda: Principal(user_id="bob", tenant_key=tenant)
        hits = client.get("/api/search", params={"q": "warsaw"}).json()["results"]
        assert [(h["conversation_id"], h["owned"]) for h in hits] == [("conv-shared", False)]

        app.dependency_overrides[get_principal] = lambda: Principal(user_id="carol", tenant_key=tenant)
        assert client.get("/api/search", params={"q": "warsaw"}).json()["results"] == []


def test_an_erased_conversation_is_not_searched(client):
    client.post("/agui", json=_run("conv-gone", "Warsaw"))
    client.delete("/api/conversations", params={"conversation_id": "conv-gone"})
    assert client.get("/api/search", params={"q": "warsaw"}).json()["results"] == []


def test_the_limits_bound_the_scan_and_the_query_is_validated(client):
    for i in range(3):
        client.post("/agui", json=_run(f"conv-{i}", "Warsaw"))
    hits = client.get("/api/search", params={"q": "warsaw"}).json()["results"]
    assert len(hits) == 1  # result_limit=1 over the 2 most recent conversations
    assert client.get("/api/search", params={"q": ""}).status_code == 422
    assert client.get("/api/search", params={"q": "x" * 201}).status_code == 422
    assert client.get("/api/search", params={"q": "  ***  "}).json()["results"] == []


def test_limits_come_from_the_environment_and_are_validated(monkeypatch):
    monkeypatch.setenv("RAGBITS_SEARCH_RESULT_LIMIT", "5")
    assert search().config()["result_limit"] == 5
    with pytest.raises(ValueError):
        search(conversation_limit=0)
