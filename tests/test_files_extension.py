"""The ``files`` extension: a tool registers a file mid-turn, the owner downloads and previews it,
nobody else learns it exists, and an erase or a retention sweep takes it away — bytes included.

Runs against the shared embedded ``db_conn`` fixture under the dev escape hatch (``RAGBITS_USER_ID``
switches the caller, exactly as ``test_serve_api.py``'s owner-isolation tests do). The stub adapter
plays the role of an agent whose tool produced a document.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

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
from rb2.core.files import FileRef
from rb2.core.identity import Principal
from rb2.files import (
    GENERATED_EVENT,
    FileNotOwned,
    FilesService,
    TableFileStorage,
    files,
    register_generated_file,
    service_of,
)
from rb2.files.store import BYTES, GENERATED, PAGES, TOMBSTONES, GeneratedFileStore
from rb2.history.tables import now_utc
from rb2.serve.app import build_fastapi_app

_STUB_STAMP = MemoryStamp(sdk="stub", version="1")
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class ProducingAdapter:
    """An agent whose one tool writes a document and registers it — through the ambient seam, with
    no handle on the turn, as a bring-your-own-agent tool would."""

    sdk = "stub"

    def __init__(self) -> None:
        self.produce: dict | None = None
        self.last = None

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        if self.produce is not None:
            self.last = await register_generated_file(**self.produce)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="done")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _run(thread_id: str, text: str = "make me a report") -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _sse_events(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")]


async def _render_two_pages(name: str, mime_type: str, data: bytes) -> list[bytes]:
    return [b"PNG-page-1", b"PNG-page-2"]


@pytest.fixture
def adapter():
    return ProducingAdapter()


@pytest.fixture
def client(db_conn, tenant, monkeypatch, adapter):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    extensions = discover_extensions()
    extensions["files"] = files(render_pages=_render_two_pages, retention_days=30)
    app = build_fastapi_app(adapters={"stub": adapter}, db=db_conn, extensions=extensions)
    with TestClient(app) as test_client:
        test_client.app = app  # type: ignore[attr-defined]
        yield test_client


def _produce(client, adapter, thread: str, **overrides) -> dict:
    adapter.produce = {"name": "report.docx", "data": b"DOCX-BYTES", "mime_type": DOCX, **overrides}
    response = client.post("/agui", json=_run(thread))
    assert response.status_code == 200
    return response


# --- registration from a tool, and the wire -------------------------------------------------------


def test_a_tool_registers_a_file_and_the_turn_announces_it(client, adapter, db_conn, tenant):
    """The whole loop: a tool with no handle on the turn stores a file for the person the turn ran
    for, and once the turn is on record the client is told about it as a ``files.generated`` event
    carrying the same payload the listing route will serve."""
    response = _produce(client, adapter, "c1", metadata={"format": "docx"})
    stored = adapter.last
    assert stored is not None
    assert stored.owner_user_id == "alice"
    assert stored.conversation_id == "c1"
    assert stored.page_count == 2  # the configured renderer ran at registration
    assert stored.version == 1 and stored.parent_id is None

    events = [e for e in _sse_events(response.text) if e.get("type") == "CUSTOM" and e.get("name") == GENERATED_EVENT]
    assert len(events) == 1
    value = events[0]["value"]
    assert value == stored.to_payload()
    assert value["download_url"] == f"/api/files/{stored.file_id}"
    assert value["page_urls"] == [f"/api/files/{stored.file_id}/pages/1", f"/api/files/{stored.file_id}/pages/2"]
    assert value["metadata"] == {"format": "docx"}

    # The turn's persist committed first: the row is there, and the bytes are in the built-in table.
    with db_conn.read() as view:
        assert view.get(GENERATED, (tenant, stored.file_id)) is not None
        assert view.get(BYTES, (tenant, "alice", stored.ref.key))["data"] == b"DOCX-BYTES"
        assert len(view.prefix(PAGES, tenant, stored.file_id)) == 2


def test_registering_outside_a_turn_is_an_error():
    """Unlike ``emit_artifact``, there is no sensible no-op: a file needs an owner."""
    import asyncio

    with pytest.raises(RuntimeError, match="outside a served turn"):
        asyncio.run(register_generated_file("x.txt", b"x", "text/plain"))


def test_the_tool_may_hand_over_its_own_pages_and_skip_the_renderer(client, adapter):
    """A tool that rendered pages to review its own output passes them; the renderer is for tools
    that did not."""
    _produce(client, adapter, "c-pages", pages=[b"P1", b"P2", b"P3"])
    stored = adapter.last
    assert stored.page_count == 3
    page = client.get(f"/api/files/{stored.file_id}/pages/3")
    assert page.status_code == 200
    assert page.content == b"P3"
    assert page.headers["content-type"] == "image/png"
    assert "immutable" in page.headers["cache-control"]
    assert page.headers["x-content-type-options"] == "nosniff"


def test_a_revision_names_its_parent_and_counts_the_version(client, adapter):
    _produce(client, adapter, "c-rev")
    first = adapter.last
    _produce(client, adapter, "c-rev", parent_id=first.file_id)
    second = adapter.last
    assert second.version == 2 and second.parent_id == first.file_id
    assert second.file_id != first.file_id
    # The parent is untouched — a revision is a new file, never an edit.
    assert client.get(f"/api/files/{first.file_id}").content == b"DOCX-BYTES"


@pytest.mark.asyncio
async def test_a_revision_of_someone_elses_file_is_refused_without_disclosing_it(db_conn, tenant):
    """``parent_id`` is caller-supplied; a stranger's id must read as no such file."""
    service = FilesService(db=db_conn, storage=TableFileStorage(db_conn))
    theirs = await service.register(
        tenant_id=tenant, owner_user_id="bob", conversation_id="c", name="a.txt", data=b"a", mime_type="text/plain"
    )
    with pytest.raises(FileNotOwned):
        await service.register(
            tenant_id=tenant,
            owner_user_id="alice",
            conversation_id="c",
            name="b.txt",
            data=b"b",
            mime_type="text/plain",
            parent_id=theirs.file_id,
        )


# --- the owner's reads, and the non-disclosing 404 ----------------------------------------------------


def test_the_owner_downloads_as_an_attachment(client, adapter):
    _produce(client, adapter, "c-dl", name='quarterly "Q3".docx')
    stored = adapter.last
    response = client.get(f"/api/files/{stored.file_id}")
    assert response.status_code == 200
    assert response.content == b"DOCX-BYTES"
    assert response.headers["content-type"].startswith(DOCX)
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''quarterly%20%22Q3%22.docx" in disposition
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, max-age=3600"


def test_legacy_uuid_download_and_preview_links_keep_owner_checks(client, adapter, monkeypatch):
    _produce(client, adapter, "legacy-links")
    legacy_id = str(uuid.UUID(adapter.last.file_id))
    assert client.get(f"/api/files/{legacy_id}").content == b"DOCX-BYTES"
    preview = client.get(f"/api/files/{legacy_id}/pages/1")
    assert preview.status_code == 200
    assert preview.content == client.get(f"/api/files/{adapter.last.file_id}/pages/1").content
    monkeypatch.setenv("RAGBITS_USER_ID", "someone-else")
    assert client.get(f"/api/files/{legacy_id}").status_code == 404
    assert client.get(f"/api/files/{legacy_id}/pages/1").status_code == 404


def test_a_stranger_gets_the_same_404_as_a_missing_file(client, adapter, monkeypatch):
    """Decision 17: download and preview are the owner's. A same-tenant stranger, a made-up id and
    a malformed id are indistinguishable — the ids are guessable in shape, and confirming one
    exists would leak what other people generated."""
    _produce(client, adapter, "c-private")
    stored = adapter.last

    monkeypatch.setenv("RAGBITS_USER_ID", "mallory")
    for path in (
        f"/api/files/{stored.file_id}",
        f"/api/files/{stored.file_id}/pages/1",
        "/api/files/" + "0" * 32,
        "/api/files/not-an-id",
        "/api/files/../etc/passwd",
    ):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.json() in ({"detail": "file not found"}, {"detail": "page not found"}, {"detail": "Not Found"})
    # And the listing for that conversation shows the stranger nothing — not a 404, an empty list.
    assert client.get("/api/files", params={"conversation_id": "c-private"}).json() == {"files": []}

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert client.get(f"/api/files/{stored.file_id}").status_code == 200


def test_a_page_past_the_end_is_a_404(client, adapter):
    _produce(client, adapter, "c-pg")
    assert client.get(f"/api/files/{adapter.last.file_id}/pages/3").status_code == 404
    assert client.get(f"/api/files/{adapter.last.file_id}/pages/0").status_code == 404


def test_the_listing_is_per_conversation_oldest_first_and_per_owner_newest_first(client, adapter):
    _produce(client, adapter, "c-list", name="one.docx")
    one = adapter.last
    _produce(client, adapter, "c-list", name="two.docx")
    two = adapter.last
    _produce(client, adapter, "c-other", name="three.docx")
    three = adapter.last

    listed = client.get("/api/files", params={"conversation_id": "c-list"}).json()["files"]
    assert [f["file_id"] for f in listed] == [one.file_id, two.file_id]
    assert listed[0] == one.to_payload()

    mine = client.get("/api/files").json()["files"]
    assert [f["file_id"] for f in mine][:3] == [three.file_id, two.file_id, one.file_id]


def test_the_replay_payload_lists_the_owners_files(client, adapter):
    """``augment_conversation`` puts the same list on the replay for channels that read it."""
    _produce(client, adapter, "c-replay")
    replay = client.get("/api/conversations/replay", params={"conversation_id": "c-replay"}).json()
    assert [f["file_id"] for f in replay["files"]] == [adapter.last.file_id]


# --- erasure and retention take the bytes too ------------------------------------------------------------


def test_erasing_the_conversation_removes_the_file_and_frees_its_bytes(client, adapter, db_conn, tenant):
    """A generated file is the conversation's content: its rows go inside the erase transaction,
    its bytes are tombstoned for the sweep, and the sweep frees them from the storage."""
    _produce(client, adapter, "c-erase")
    stored = adapter.last
    assert client.delete("/api/conversations", params={"conversation_id": "c-erase"}).status_code == 204

    assert client.get(f"/api/files/{stored.file_id}").status_code == 404
    with db_conn.read() as view:
        assert view.get(GENERATED, (tenant, stored.file_id)) is None
        assert view.prefix(PAGES, tenant, stored.file_id) == []
        tombstones = view.prefix(TOMBSTONES, tenant)
        assert {key[2] for key, _ in tombstones} == {
            stored.ref.key,
            *(f"generated/{stored.file_id}/pages/{n}.png" for n in (1, 2)),
        }
        assert view.get(BYTES, (tenant, "alice", stored.ref.key)) is not None  # not yet: the sweep's job

    import asyncio

    result = asyncio.run(_sweep(service_of(client.app)))
    assert result["deleted_bytes"] == 3
    with db_conn.read() as view:
        assert view.get(BYTES, (tenant, "alice", stored.ref.key)) is None
        assert view.prefix(TOMBSTONES, tenant) == []


async def _sweep(service, **kwargs):
    return await service.sweep(**kwargs)


def test_retention_expires_old_files_on_the_sweep(client, adapter, db_conn, tenant):
    _produce(client, adapter, "c-old")
    old = adapter.last
    # Age the row past the 30-day window the fixture configured.
    store = GeneratedFileStore(db_conn)
    import asyncio

    from rb2.files.store import BY_CREATED, FILES_MODULE
    from rb2.history.tables import to_us

    with db_conn.write_sync(FILES_MODULE.module_id) as txn:
        row = txn.get(GENERATED, (tenant, old.file_id))
        txn.delete(BY_CREATED, (to_us(row["created_at"]), tenant, old.file_id))
        row["created_at"] = now_utc() - timedelta(days=31)
        txn.put(GENERATED, (tenant, old.file_id), row)
        txn.put(BY_CREATED, (to_us(row["created_at"]), tenant, old.file_id), {})
    _produce(client, adapter, "c-new")
    fresh = adapter.last

    result = asyncio.run(_sweep(service_of(client.app)))
    assert result["expired"] >= 1
    assert store.get_in is not None
    assert client.get(f"/api/files/{old.file_id}").status_code == 404
    assert client.get(f"/api/files/{fresh.file_id}").status_code == 200


# --- the built-in storage honours the seam ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_table_storage_round_trips_lists_and_forgets(db_conn, tenant):
    storage = TableFileStorage(db_conn)
    ref = await storage.put(tenant, "alice", "generated/x/a.txt", b"hello", content_type="text/plain")
    assert ref == FileRef(
        tenant_id=tenant, owner_id="alice", key="generated/x/a.txt", content_type="text/plain", size=5
    )
    assert await storage.get(ref) == b"hello"
    await storage.put(tenant, "alice", "generated/y/b.txt", b"bye", content_type="text/plain")
    assert [r.key for r in await storage.list(tenant, "alice", "generated/x/")] == ["generated/x/a.txt"]
    assert [r.key for r in await storage.list(tenant, "alice")] == ["generated/x/a.txt", "generated/y/b.txt"]
    assert await storage.list(tenant, "bob") == []
    await storage.delete(ref)
    assert await storage.get(ref) is None
    await storage.delete(ref)  # idempotent


@pytest.mark.asyncio
async def test_a_renderer_that_fails_stores_the_file_without_a_preview(db_conn, tenant):
    async def broken(name, mime_type, data):
        raise RuntimeError("no libreoffice here")

    service = FilesService(db=db_conn, storage=TableFileStorage(db_conn), render_pages=broken)
    stored = await service.register(
        tenant_id=tenant, owner_user_id="alice", conversation_id=None, name="a.docx", data=b"a", mime_type=DOCX
    )
    assert stored.page_count == 0
    principal = Principal(user_id="alice", tenant_key=tenant)
    assert await service.download(principal, stored.file_id) == (stored, b"a")
    assert await service.page(principal, stored.file_id, 1) is None


@pytest.mark.parametrize("conversation_action", [True, False])
def test_the_files_action_is_published_as_the_application_set_it(conversation_action):
    assert files(conversation_action=conversation_action).config() == {
        "enabled": True,
        "previews": False,
        "conversation_action": conversation_action,
    }


@pytest.mark.asyncio
async def test_delayed_upload_cannot_publish_after_tenant_erasure(db_conn, tenant):
    import asyncio

    from rb2.files.store import FILES_MODULE, INTENTS, erase_tenant

    started, resume = asyncio.Event(), asyncio.Event()

    class Delayed(TableFileStorage):
        async def put(self, *args, **kwargs):
            started.set()
            await resume.wait()
            return await super().put(*args, **kwargs)

    service = FilesService(db=db_conn, storage=Delayed(db_conn))
    upload = asyncio.create_task(
        service.register(
            tenant_id=tenant,
            owner_user_id="alice",
            conversation_id="c",
            name="x",
            data=b"late",
            mime_type="text/plain",
            pages=[b"preview"],
        )
    )
    await started.wait()
    with db_conn.write_sync(FILES_MODULE.module_id, replicate=False) as txn:
        erase_tenant(txn, tenant)
    assert (await service.sweep())["deleted_bytes"] == 0
    resume.set()
    with pytest.raises(ValueError, match="erased"):
        await upload
    assert await service.store.alist_for_owner(tenant, "alice") == []
    assert (await service.sweep())["deleted_bytes"] == 2
    with db_conn.read() as view:
        assert view.range(INTENTS) == []
    assert await service.storage.list(tenant, "alice") == []


@pytest.mark.asyncio
async def test_tenant_erasure_keeps_external_cleanup_until_acknowledged(db_conn, tenant):
    from rb2.files.store import FILES_MODULE, erase_tenant

    class External:
        def __init__(self):
            self.inner = TableFileStorage(db_conn)
            self.fail = True

        async def put(self, *args, **kwargs):
            return await self.inner.put(*args, **kwargs)

        async def delete(self, ref):
            if self.fail:
                raise OSError("offline")
            await self.inner.delete(ref)

    storage = External()
    service = FilesService(db=db_conn, storage=storage)
    await service.register(
        tenant_id=tenant, owner_user_id="alice", conversation_id=None, name="x", data=b"data", mime_type="text/plain"
    )
    with db_conn.write_sync(FILES_MODULE.module_id, replicate=False) as txn:
        erase_tenant(txn, tenant)
    await service.sweep()
    assert len(service.store.take_tombstones()) == 1
    storage.fail = False
    assert (await FilesService(db=db_conn, storage=storage).sweep())["deleted_bytes"] == 1
    assert service.store.take_tombstones() == []


@pytest.mark.asyncio
async def test_interrupted_external_write_waits_for_storage_settlement(db_conn, tenant):
    from rb2.ext.files import FileRef
    from rb2.files.store import INTENTS

    class External:
        ready = False

        def __init__(self):
            self.data = {}

        async def put(self, tenant_id, owner_id, key, data, *, content_type):
            ref = FileRef(tenant_id, owner_id, key, content_type, len(data))
            self.data[ref.key] = data
            raise OSError("connection lost before acknowledgement")

        async def settle_writes(self, refs):
            return self.ready

        async def delete(self, ref):
            self.data.pop(ref.key, None)

    storage = External()
    with pytest.raises(OSError):
        await FilesService(db_conn, storage).register(
            tenant_id=tenant,
            owner_user_id="alice",
            conversation_id=None,
            name="x",
            data=b"partial",
            mime_type="text/plain",
            pages=[b"preview"],
        )
    recovered = FilesService(db_conn, storage)
    assert (await recovered.sweep())["deleted_bytes"] == 0
    with db_conn.read() as view:
        assert len(view.range(INTENTS)) == 1
    assert storage.data
    storage.ready = True
    assert (await recovered.sweep())["deleted_bytes"] == 2
    assert storage.data == {}


@pytest.mark.asyncio
async def test_cancelled_registration_keeps_cleanup_behind_its_upload(db_conn, tenant):
    import asyncio

    started, resume = asyncio.Event(), asyncio.Event()

    class Delayed(TableFileStorage):
        async def put(self, *args, **kwargs):
            started.set()
            await resume.wait()
            return await super().put(*args, **kwargs)

    service = FilesService(db_conn, Delayed(db_conn))
    upload = asyncio.create_task(
        service.register(
            tenant_id=tenant,
            owner_user_id="alice",
            conversation_id=None,
            name="x",
            data=b"late",
            mime_type="text/plain",
        )
    )
    await started.wait()
    upload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await upload
    assert (await service.sweep())["deleted_bytes"] == 0
    resume.set()
    await asyncio.gather(*service._uploads)
    await asyncio.sleep(0)  # run the upload-completion callback
    assert (await service.sweep())["deleted_bytes"] == 1
    assert await service.storage.list(tenant, "alice") == []
