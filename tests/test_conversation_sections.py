"""``payload["sections"]``: an extension's named group of conversation rows, lifted out of the
owned list by its ``augment_conversation_list`` hook (the contract is in ``rb2.core.hooks``)."""

from __future__ import annotations

import pytest
import rb2.search
import rb2.shares
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import ConversationReads, Extension, Server
from rb2.core.store import Permission
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.shares.store import ConversationShareStore

_STAMP = MemoryStamp(sdk="stub", version="1")
SECTION_PREFIX = "pinned-"


class StubAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hi")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class PinnedSectionReads(ConversationReads):
    """Lifts the caller's ``pinned-*`` conversations out of the owned list into one section."""

    def __init__(self, *, searchable: bool | None = None) -> None:
        self.searchable = searchable

    async def augment_conversation_list(self, principal, db, payload):  # noqa: ANN001 — hook protocol
        rows = payload["conversations"]
        moved = [row for row in rows if row["owned"] and row["conversation_id"].startswith(SECTION_PREFIX)]
        moved_ids = {row["conversation_id"] for row in moved}
        payload["conversations"] = [row for row in rows if row["conversation_id"] not in moved_ids]
        section = {
            "id": "pinned",
            "title": "Pinned",
            "conversations": moved,
            "delete_hint": "Gone for good.",
            "collapsible": True,
            "collapsed": True,
        }
        if self.searchable is not None:
            section["searchable"] = self.searchable
        payload["sections"] = [*payload.get("sections", []), section]
        return payload


def _run(thread_id: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _bearer(user_id: str, tenant: str) -> dict[str, str]:
    return signed_user_headers(user_id, tenant)


def _client(db_conn, monkeypatch: pytest.MonkeyPatch, ext_id: str) -> TestClient:
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = resolve_extensions(
        overrides={
            ext_id: Extension(id=ext_id, server=Server(conversation_reads=PinnedSectionReads())),
            "shares": rb2.shares.shares(),
        }
    )
    return TestClient(build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extensions=extensions))


@pytest.fixture(params=["aaa_sections", "zzz_sections"])
def section_client(request: pytest.FixtureRequest, db_conn, monkeypatch: pytest.MonkeyPatch):
    with _client(db_conn, monkeypatch, request.param) as client:
        yield client


def _listing(client: TestClient, tenant: str, user: str = "alice") -> dict:
    return client.get("/api/conversations", headers=_bearer(user, tenant)).json()


def test_rows_moved_into_a_section_leave_the_owned_list(section_client, tenant):
    for thread in ("plain", f"{SECTION_PREFIX}one", f"{SECTION_PREFIX}two"):
        section_client.post("/agui", json=_run(thread), headers=_bearer("alice", tenant))

    listing = _listing(section_client, tenant)

    assert [row["conversation_id"] for row in listing["conversations"]] == ["plain"]
    (section,) = listing["sections"]
    assert section["id"] == "pinned"
    assert {row["conversation_id"] for row in section["conversations"]} == {
        f"{SECTION_PREFIX}one",
        f"{SECTION_PREFIX}two",
    }
    assert all(row["owned"] is True for row in section["conversations"])
    assert section["delete_hint"] == "Gone for good."
    assert section["collapsible"] is True and section["collapsed"] is True


def test_shares_stamps_owned_rows_in_the_list_and_in_sections_whichever_hook_runs_first(
    section_client, db_conn, tenant
):
    section_client.post("/agui", json=_run("plain"), headers=_bearer("alice", tenant))
    section_client.post("/agui", json=_run(f"{SECTION_PREFIX}one"), headers=_bearer("alice", tenant))
    for conversation_id in ("plain", f"{SECTION_PREFIX}one"):
        ConversationShareStore(db_conn).create_share(
            tenant, conversation_id, "bob", granted_by="alice", permission=Permission.READ
        )

    listing = _listing(section_client, tenant)

    (plain,) = listing["conversations"]
    assert plain["shared_with"] == 1
    (moved,) = listing["sections"][0]["conversations"]
    assert moved["conversation_id"] == f"{SECTION_PREFIX}one"
    assert moved["shared_with"] == 1


def test_deleting_a_section_row_removes_it_from_the_section(section_client, tenant):
    section_client.post("/agui", json=_run("plain"), headers=_bearer("alice", tenant))
    section_client.post("/agui", json=_run(f"{SECTION_PREFIX}one"), headers=_bearer("alice", tenant))

    deleted = section_client.delete(
        "/api/conversations", params={"conversation_id": f"{SECTION_PREFIX}one"}, headers=_bearer("alice", tenant)
    )
    listing = _listing(section_client, tenant)

    assert deleted.status_code == 204
    assert listing["sections"][0]["conversations"] == []
    assert [row["conversation_id"] for row in listing["conversations"]] == ["plain"]


def test_a_server_without_a_sections_hook_lists_no_sections_key(db_conn, tenant, monkeypatch):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extensions=resolve_extensions())
    with TestClient(app) as client:
        client.post("/agui", json=_run("plain"), headers=_bearer("alice", tenant))

        assert "sections" not in _listing(client, tenant)


@pytest.mark.parametrize(("searchable", "found"), [(True, {"plain", f"{SECTION_PREFIX}one"}), (None, {"plain"})])
def test_search_reaches_a_section_only_when_it_is_searchable(db_conn, tenant, monkeypatch, searchable, found):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = resolve_extensions(
        overrides={
            "sections": Extension(
                id="sections", server=Server(conversation_reads=PinnedSectionReads(searchable=searchable))
            ),
            "search": rb2.search.search(),
        }
    )
    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extensions=extensions)
    with TestClient(app) as client:
        for thread in ("plain", f"{SECTION_PREFIX}one"):
            client.post("/agui", json=_run(thread), headers=_bearer("alice", tenant))

        hits = client.get("/api/search", params={"q": "hello"}, headers=_bearer("alice", tenant)).json()["results"]

    assert {hit["conversation_id"] for hit in hits} == found


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
