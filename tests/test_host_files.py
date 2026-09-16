"""Attachments and file access behind the host (ADR 0127 §3, T11).

What these assert, in the order the acceptance criteria state them: a conversation reaches only
the files the host linked to *it* (a cross-conversation read and a forged reference both fail); a
continuation after a runtime replacement loads its authorized files with nothing durable on the
runtime's side; bytes move in chunks in both directions; and retention, generated-file ownership,
content validation and deletion behave the same on every record backend.

The service half runs against every record backend through ``storage_db``; the transport half
runs once, over an in-process ASGI transport, because what it adds is the channel rather than the
store.
"""

from __future__ import annotations

import warnings

import httpx
import pytest
from fastapi import FastAPI
from rb2.core.artifacts import UploadLimits
from rb2.history import blobs as blob_module
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history.blobs import (
    BLOB_SCHEME,
    ORIGIN_GENERATED,
    BlobTooLarge,
    RecordBlobStore,
    chunked,
    join_chunks,
    make_ref,
    open_stream,
    put_stream,
    record_blob_refs,
)
from rb2.history.retention import erase_conversation
from rb2.history.tables import BLOBS, CONVERSATION_BLOBS, CORE, CORE_SCHEMA
from rb2.host.errors import (
    BadRequest,
    CapabilityRevoked,
    NotFound,
    PayloadTooLarge,
    UnsupportedOperation,
)
from rb2.host.files import FilePolicy, HostFileService
from rb2.host.commit_pipeline import REFUSED_POLICY, HostCommitPipeline
from rb2.host.session_client import ConversationSessionClient
from rb2.host.session_transport import Transport, TransportPolicy, session_router
from rb2.db import Context, Database, apply_schemas

from .test_session_service import NOW, a_run, seed_conversation

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

#: A ref of the right shape that names bytes nobody ever stored — what a forged reference looks
#: like from the host's side, since a runtime cannot invent a link row.
FORGED = f"{BLOB_SCHEME}{'a' * 64}"


# --- fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def db(storage_db: Database) -> Database:
    apply_schemas(storage_db, {"core": CORE_SCHEMA, hs.HOST.module_id: hs.HOST_SCHEMA})
    return storage_db


@pytest.fixture
def store(db: Database) -> RecordBlobStore:
    return RecordBlobStore(db)


@pytest.fixture
def authority(db: Database, store: RecordBlobStore) -> SessionAuthority:
    return SessionAuthority(db, secret=b"0" * 32, blobs=store, clock=lambda: NOW)


@pytest.fixture
def run(db: Database) -> hs.RunRecord:
    seed_conversation(db, "t1", "c1", owner="alice", events=2)
    return hs.admit_run(db, a_run())


@pytest.fixture
def session(authority: SessionAuthority, run: hs.RunRecord):
    return authority.open(authority.issue(run))


def link_row(db: Database, tenant: str, conversation_id: str, ref: str) -> dict | None:
    with db.read() as view:
        return view.get(CONVERSATION_BLOBS, (tenant, conversation_id, ref))


# --- the rename -------------------------------------------------------------------------------


class TestTheBackendNeutralName:
    """The store is named for what it is (a record store), not for the one backend it had."""

    def test_the_old_name_still_imports_and_is_the_same_class(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            legacy = blob_module.RedbBlobStore
        assert legacy is RecordBlobStore
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)

    def test_an_unknown_attribute_is_still_an_attribute_error(self):
        with pytest.raises(AttributeError):
            blob_module.PostgresBlobStore

    def test_rows_keep_the_storage_marker_every_reader_already_knows(self, db, store):
        """The class was renamed; the value written into the row was not. The import scanners
        read ``storage`` to decide where a blob's bytes are, and a new spelling would strand
        every row already written on every backend."""
        ref = store.put(b"bytes", "text/plain", tenant_id="t1")
        with db.read() as view:
            assert view.get(BLOBS, ("t1", ref))["storage"] == blob_module.STORAGE_INLINE


# --- the store's chunked half -----------------------------------------------------------------


class TestChunkedStore:
    def test_a_blob_comes_back_in_chunks_and_joins_to_what_went_in(self, store):
        data = b"x" * (3 * 1024) + b"tail"
        ref = store.put(data, "application/octet-stream", tenant_id="t1")
        read = store.open_stream(ref, tenant_id="t1", chunk_bytes=1024)
        assert (read.ref, read.media_type, read.byte_size) == (ref, "application/octet-stream", len(data))
        pieces = list(read.chunks)
        assert len(pieces) > 1 and b"".join(pieces) == data

    def test_an_empty_file_is_a_file(self, store):
        ref = store.put(b"", "text/plain", tenant_id="t1")
        assert store.open_stream(ref, tenant_id="t1").read() == b""

    def test_stat_answers_without_handing_out_bytes(self, store):
        ref = store.put(b"12345", "image/png", tenant_id="t1")
        assert store.stat(ref, tenant_id="t1") == ("image/png", 5)

    def test_a_streamed_write_stores_what_a_buffered_one_would(self, store):
        data = b"chunk-a" + b"chunk-b"
        streamed = store.put_stream([b"chunk-a", b"chunk-b"], "text/plain", tenant_id="t1")
        assert streamed == make_ref(data)
        assert store.get(streamed, tenant_id="t1") == (data, "text/plain")

    def test_the_cap_is_decided_while_the_chunks_are_consumed(self, store):
        """Not after: the generator is never pulled past the chunk that crosses the cap, which is
        the difference between a bound and a hope when the sender is a compromised runtime."""
        pulled: list[int] = []

        def sending():
            for index in range(100):
                pulled.append(index)
                yield b"x" * 10

        with pytest.raises(BlobTooLarge):
            store.put_stream(sending(), "text/plain", tenant_id="t1", max_bytes=25)
        assert len(pulled) == 3
        with store.db.read() as view:
            assert not list(view.prefix(BLOBS, "t1"))

    def test_the_seam_falls_back_for_a_store_that_only_buffers(self, store):
        """``open_stream``/``put_stream`` are functions over the seam, so an application's own
        BlobStore keeps working without growing two methods."""

        class BufferedOnly:
            def __init__(self, inner):
                self.inner = inner

            def put(self, data, media_type, *, tenant_id):
                return self.inner.put(data, media_type, tenant_id=tenant_id)

            def get(self, ref, *, tenant_id):
                return self.inner.get(ref, tenant_id=tenant_id)

        buffered = BufferedOnly(store)
        ref = put_stream(buffered, [b"ab", b"cd"], "text/plain", tenant_id="t1")
        assert open_stream(buffered, ref, tenant_id="t1", chunk_bytes=1).read() == b"abcd"
        with pytest.raises(BlobTooLarge):
            put_stream(buffered, [b"ab", b"cd"], "text/plain", tenant_id="t1", max_bytes=3)

    def test_chunking_helpers_are_total(self):
        assert list(chunked(b"abcd", 2)) == [b"ab", b"cd"]
        assert list(chunked(b"", 2)) == []
        assert list(chunked(b"abc", 0)) == [b"a", b"b", b"c"]  # a zero chunk size is not a hang
        assert join_chunks([b"a", bytearray(b"b")]) == b"ab"


# --- content rules ----------------------------------------------------------------------------


class TestFilePolicy:
    def test_a_media_type_must_look_like_one(self):
        policy = FilePolicy()
        assert policy.media_type("text/plain; charset=utf-8") == "text/plain; charset=utf-8"
        for refused in ("", "   ", "notatype", 7, None, "text/plain\nx-injected: 1", "a/" + "b" * 300):
            with pytest.raises(BadRequest):
                policy.media_type(refused)

    def test_an_allow_list_refuses_what_an_upload_of_the_same_bytes_would_be_refused(self):
        """A runtime's file passes the deployment's own upload rules: an agent talked into
        writing a file is as untrusted a source as a browser."""
        policy = FilePolicy.from_upload_limits(UploadLimits(max_bytes=64, allowed_mime_types=("image/png",)))
        assert policy.max_bytes == 64
        assert policy.media_type("image/png; x=1") == "image/png; x=1"
        with pytest.raises(BadRequest):
            policy.media_type("application/x-sh")

    def test_a_policy_refuses_a_nonsense_cap(self):
        for bad in (0, -1, "10", True):
            with pytest.raises(ValueError):
                FilePolicy(max_bytes=bad)
        with pytest.raises(ValueError):
            FilePolicy(allowed_media_types="image/png")


class TestHostFileService:
    def test_it_stores_validates_and_reports_what_it_kept(self, store):
        files = HostFileService(store, policy=FilePolicy(max_bytes=32, chunk_bytes=4))
        stored = files.store_file([b"abcd", b"efgh"], "text/plain", tenant_id="t1")
        assert (stored.byte_size, stored.media_type) == (8, "text/plain")
        assert files.open(stored.ref, tenant_id="t1").read() == b"abcdefgh"
        assert len(list(files.open(stored.ref, tenant_id="t1").chunks)) == 2

    def test_an_oversized_file_is_the_hosts_refusal_not_the_stores_error(self, store):
        files = HostFileService(store, policy=FilePolicy(max_bytes=4))
        with pytest.raises(PayloadTooLarge):
            files.store_file(b"12345", "text/plain", tenant_id="t1")

    def test_bytes_that_are_not_bytes_are_refused(self, store):
        files = HostFileService(store)
        for bad in ("a string is not a file", 7, [b"ok", "not ok"]):
            with pytest.raises(BadRequest):
                files.store_file(bad, "text/plain", tenant_id="t1")

    def test_an_absent_blob_and_a_bytes_less_row_are_the_same_answer(self, db, store):
        files = HostFileService(store)
        with pytest.raises(NotFound):
            files.open(FORGED, tenant_id="t1")
        ref = store.put(b"tiered away", "text/plain", tenant_id="t1")
        with db.write_sync(CORE.module_id, replicate=Context("t1")) as txn:
            row = txn.get(BLOBS, ("t1", ref))
            txn.put(BLOBS, ("t1", ref), {**row, "data": None, "storage": "aggregate"})
        with pytest.raises(NotFound):
            files.open(ref, tenant_id="t1")


# --- what a capability reaches ------------------------------------------------------------------


class TestScopedFileAccess:
    def test_a_cross_conversation_read_fails(self, db, store, session):
        """The only grant is the link the host wrote for *this* conversation."""
        theirs = store.put(b"another conversation's file", "text/plain", tenant_id="t1")
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c-other")) as txn:
            record_blob_refs(txn, "t1", "c-other", [theirs], link=True)
        with pytest.raises(NotFound):
            session.files_open(theirs)
        with pytest.raises(NotFound):
            session.files_get(theirs)

    def test_a_cross_tenant_read_fails_even_for_the_same_conversation_id(self, db, store, session):
        elsewhere = store.put(b"another tenant's file", "text/plain", tenant_id="t2")
        with db.write_sync(CORE.module_id, replicate=Context("t2", "c1")) as txn:
            record_blob_refs(txn, "t2", "c1", [elsewhere], link=True)
        with pytest.raises(NotFound):
            session.files_open(elsewhere)

    def test_a_forged_reference_fails(self, session):
        with pytest.raises(NotFound):
            session.files_open(FORGED)
        with pytest.raises(NotFound):
            session.files_reference(FORGED)

    def test_a_reference_that_is_not_one_is_refused_before_any_lookup(self, session):
        for bad in ("../../etc/passwd", "/blobs/" + "a" * 64, "http://elsewhere/x", "", 7):
            with pytest.raises(BadRequest):
                session.files_open(bad)

    def test_a_mention_grants_nothing(self, db, store, session):
        mentioned = store.put(b"quoted in a transcript", "text/plain", tenant_id="t1")
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            record_blob_refs(txn, "t1", "c1", [mentioned], link=False)
        with pytest.raises(NotFound):
            session.files_open(mentioned)

    def test_put_stores_links_and_streams_back(self, session):
        ref = session.files_put_stream([b"gener", b"ated"], "text/plain")
        opened = session.files_open(ref)
        assert (opened.media_type, opened.byte_size) == ("text/plain", 9)
        assert opened.read() == b"generated"
        assert session.files_get(ref).data == b"generated"

    def test_a_generated_file_records_the_run_that_made_it(self, db, session):
        ref = session.files_put(b"artifact", "text/plain")
        row = link_row(db, "t1", "c1", ref)
        assert row["link"] is True
        assert (row["origin"], row["run_id"]) == (ORIGIN_GENERATED, "run-1")

    def test_a_re_attach_does_not_re_attribute_the_file(self, db, authority, session, run):
        """``files.reference`` is the idempotent re-attach a resumed run makes; it must not
        rewrite the provenance of a file an earlier run generated."""
        ref = session.files_put(b"artifact", "text/plain")
        hs.release_run(db, "run-1")
        hs.admit_run(db, a_run(run_id="run-2", generation=2))
        resumed = authority.open(authority.issue(hs.get_run(db, "run-2")))
        assert resumed.files_reference(ref) == ref
        row = link_row(db, "t1", "c1", ref)
        assert (row["origin"], row["run_id"]) == (ORIGIN_GENERATED, "run-1")

    def test_the_content_rules_apply_to_a_runtimes_file(self, db, store, run):
        limits = UploadLimits(max_bytes=8, allowed_mime_types=("text/plain",))
        host = SessionAuthority(
            db,
            secret=b"0" * 32,
            files=HostFileService(store, policy=FilePolicy.from_upload_limits(limits)),
            clock=lambda: NOW,
        )
        session = host.open(host.issue(run))
        assert session.files_put(b"12345678", "text/plain")
        with pytest.raises(PayloadTooLarge):
            session.files_put(b"123456789", "text/plain")
        with pytest.raises(BadRequest):
            session.files_put(b"#!/bin/sh", "application/x-sh")

    def test_a_host_with_no_file_service_serves_no_files(self, db, run):
        bare = SessionAuthority(db, secret=b"0" * 32, clock=lambda: NOW)
        session = bare.open(bare.issue(run))
        for call in (
            lambda: session.files_put(b"x", "text/plain"),
            lambda: session.files_open(FORGED),
        ):
            with pytest.raises(UnsupportedOperation):
                call()

    def test_a_service_and_a_policy_are_not_both_configuration(self, db, store):
        with pytest.raises(ValueError):
            SessionAuthority(db, blobs=store, files=HostFileService(store), file_policy=FilePolicy())


class TestContinuationAfterRuntimeReplacement:
    """The acceptance criterion: a replacement runtime loads the conversation's authorized files
    with nothing durable of its own."""

    def test_a_replacement_runtime_reads_the_file_the_replaced_one_stored(self, db, authority, session, run):
        ref = session.files_put(b"the attachment this turn needs", "text/plain")

        # The runtime is replaced: the run is released and a new generation is admitted, exactly
        # as the host does between turns. Nothing of the file travels with either runtime.
        hs.release_run(db, "run-1")
        successor = hs.admit_run(db, a_run(run_id="run-2", generation=2))
        resumed = authority.open(authority.issue(successor))

        assert resumed.files_open(ref).read() == b"the attachment this turn needs"
        assert resumed.files_reference(ref) == ref

    def test_the_replaced_runtimes_capability_no_longer_reads_anything(self, db, authority, session, run):
        ref = session.files_put(b"still here", "text/plain")
        hs.release_run(db, "run-1")
        with pytest.raises(CapabilityRevoked):
            session.files_open(ref)


# --- retention and deletion ---------------------------------------------------------------------


class TestRetentionAndDeletion:
    def test_erasing_the_conversation_takes_its_files_with_it(self, db, authority, session):
        ref = session.files_put(b"private artifact", "text/plain")
        counts = erase_conversation(db, "t1", "c1")
        assert counts["attachment_blobs"] == 1
        assert link_row(db, "t1", "c1", ref) is None
        with db.read() as view:
            assert view.get(BLOBS, ("t1", ref)) is None

    def test_bytes_another_conversation_still_links_survive_the_erasure(self, db, store, authority, session):
        ref = session.files_put(b"shared by content address", "text/plain")
        seed_conversation(db, "t1", "c2", owner="alice")
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c2")) as txn:
            record_blob_refs(txn, "t1", "c2", [ref], link=True)
        counts = erase_conversation(db, "t1", "c1")
        assert counts["attachment_blobs"] == 0
        assert store.get(ref, tenant_id="t1") == (b"shared by content address", "text/plain")

    def test_the_same_bytes_are_stored_once_per_tenant_and_never_across_them(self, store):
        first = store.put(b"identical", "text/plain", tenant_id="t1")
        again = store.put_stream([b"ident", b"ical"], "text/plain", tenant_id="t1")
        assert first == again
        elsewhere = store.put(b"identical", "text/plain", tenant_id="t2")
        assert elsewhere == first  # the ref is the content's, but the row is the tenant's
        with pytest.raises(KeyError):
            store.get(first, tenant_id="t3")


# --- over the wire --------------------------------------------------------------------------------


@pytest.fixture
def wired(authority: SessionAuthority, run: hs.RunRecord):
    app = FastAPI()
    app.include_router(session_router(authority, policy=TransportPolicy(transport=Transport.UNIX_SOCKET)))
    return app, authority.issue(run)


class TestOverTheWire:
    """One record backend, because what this adds is the channel."""

    async def test_a_file_is_uploaded_and_read_back_in_chunks(self, wired):
        app, token = wired
        async with ConversationSessionClient.over_asgi(app, token) as client:
            ref = await client.files_put(b"y" * 4096, "application/octet-stream")
            async with client.files_open(ref) as download:
                assert download.byte_size == 4096
                assert download.media_type == "application/octet-stream"
                assert download.ref == ref
                body = b"".join([chunk async for chunk in download.chunks()])
        assert body == b"y" * 4096

    async def test_a_runtime_can_upload_a_file_it_is_still_producing(self, wired):
        app, token = wired

        async def producing():
            for _ in range(4):
                yield b"z" * 8

        async with ConversationSessionClient.over_asgi(app, token) as client:
            ref = await client.files_put_stream(producing(), "text/plain")
            assert (await client.files_get(ref)).data == b"z" * 32

    async def test_an_upload_over_the_cap_is_refused_and_stores_nothing(self, db, store, run):
        app = FastAPI()
        host = SessionAuthority(db, secret=b"0" * 32, blobs=store, max_file_bytes=16, clock=lambda: NOW)
        app.include_router(session_router(host))
        async with ConversationSessionClient.over_asgi(app, host.issue(run)) as client:
            with pytest.raises(PayloadTooLarge):
                await client.files_put(b"0" * 17, "text/plain")
        with db.read() as view:
            assert not list(view.prefix(BLOBS, "t1"))

    async def test_a_cross_conversation_read_is_a_typed_refusal_on_the_wire(self, db, store, wired):
        app, token = wired
        theirs = store.put(b"not yours", "text/plain", tenant_id="t1")
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c-other")) as txn:
            record_blob_refs(txn, "t1", "c-other", [theirs], link=True)
        async with ConversationSessionClient.over_asgi(app, token) as client:
            with pytest.raises(NotFound):
                await client.files_get(theirs)
            with pytest.raises(NotFound):
                async with client.files_open(FORGED):
                    pass

    async def test_an_upload_without_a_capability_never_reaches_the_store(self, wired):
        app, _token = wired
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ragbits-host") as raw:
            response = await raw.post("/ragbits/session/v1/files.put", content=b"bytes")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "capability_invalid"
