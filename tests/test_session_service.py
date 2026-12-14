"""The conversation-scoped storage service.

What these assert, in the order the acceptance criteria state them: a capability is bound to one
project, tenant, principal, conversation, run and generation and cannot be widened; a forged or
revoked one is refused; a stale generation is fenced; an erased conversation stops a live
capability; and the surface offers no way to enumerate another conversation or to reach a
database credential. The service half runs against every record backend through ``storage_db``;
the transport and client halves run once, over an in-process ASGI transport, because what they
add is the channel rather than the store.
"""

from __future__ import annotations

import shutil
import stat
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from rb2.core.store import Permission
from rb2.db import Context, Database, apply_schemas
from rb2.history import host_schema as hs
from rb2.history.blobs import RecordBlobStore, record_blob_refs
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, CORE, CORE_SCHEMA
from rb2.host import capability as cap
from rb2.host.capability import SessionScope
from rb2.host.errors import (
    BY_CODE,
    BadRequest,
    CapabilityExpired,
    CapabilityInvalid,
    CapabilityRevoked,
    CommitConflict,
    ConversationErased,
    InsecureTransport,
    NotFound,
    NotPermitted,
    PayloadTooLarge,
    ScopeViolation,
    SessionError,
    StaleGeneration,
    UnsupportedOperation,
)
from rb2.host.session import (
    DEFAULT_PAGE_SIZE,
    OPERATIONS,
    ConversationSession,
    SessionAuthority,
    owner_only_permission,
)
from rb2.host.session_client import ConversationSessionClient
from rb2.host.session_transport import (
    SOCKET_DIR_MODE,
    SOCKET_MODE,
    Transport,
    TransportPolicy,
    session_router,
    socket_is_private,
    unix_socket_listener,
)

NOW = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)


# --- fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def db(storage_db: Database) -> Database:
    apply_schemas(storage_db, {"core": CORE_SCHEMA, hs.HOST.module_id: hs.HOST_SCHEMA})
    return storage_db


def a_run(run_id: str = "run-1", **overrides) -> hs.RunRecord:
    fields = dict(
        run_id=run_id,
        project="travel",
        tenant="t1",
        principal="alice",
        conversation_id="c1",
        scope="travel--t1--c1",
        mode="conversation",
        revision="default",
        generation=1,
        admitted_at=NOW,
    )
    fields.update(overrides)
    return hs.RunRecord(**fields)


def seed_conversation(db: Database, tenant: str, conversation_id: str, *, owner: str | None, events: int = 0) -> None:
    """A conversation row and some event log, written the way the host writes them."""
    with db.write_sync(CORE.module_id, replicate=Context(tenant, conversation_id)) as txn:
        txn.put(
            CONVERSATIONS,
            (tenant, conversation_id),
            {
                "sdk": "claude",
                "status": "active",
                "title": "trip",
                "provider_session_id": "sess-1",
                "user_id": owner,
                "created_at": NOW,
                "updated_at": NOW,
                "metadata": {"adapter_state": {"cursor": 7}},
            },
        )
        for seq in range(events):
            txn.put(
                AGUI_EVENTS,
                (tenant, conversation_id, seq),
                {"turn_index": seq // 2, "run_id": "run-1", "event": {"type": "text", "i": seq}},
            )


@pytest.fixture
def authority(db: Database) -> SessionAuthority:
    return SessionAuthority(
        db,
        secret=b"0" * 32,
        blobs=RecordBlobStore(db),
        journal=MemoryJournalStore(db),
        clock=lambda: NOW,
    )


@pytest.fixture
def run(db: Database) -> hs.RunRecord:
    seed_conversation(db, "t1", "c1", owner="alice", events=5)
    return hs.admit_run(db, a_run())


@pytest.fixture
def token(authority: SessionAuthority, run: hs.RunRecord) -> str:
    return authority.issue(run)


@pytest.fixture
def session(authority: SessionAuthority, token: str) -> ConversationSession:
    return authority.open(token)


def forge(authority: SessionAuthority, run: hs.RunRecord, **overrides) -> str:
    """A capability this host really signed, whose claims disagree with the admitted run.

    The case a signature alone cannot catch: a leaked or shared secret, or a buggy replica. The
    run record is the second copy, and it is the one that decides.
    """
    scope = cap.verify(authority.issue(run), authority.secret, at=NOW)
    return cap.mint(replace(scope, **overrides), authority.secret)


# --- the capability ----------------------------------------------------------------------------


class TestCapability:
    def test_round_trips_every_bound_field(self, authority, run):
        scope = cap.verify(authority.issue(run), authority.secret, at=NOW)
        assert (scope.project, scope.tenant, scope.principal) == ("travel", "t1", "alice")
        assert (scope.conversation_id, scope.run_id, scope.generation) == ("c1", "run-1", 1)
        assert (scope.revision, scope.mode) == ("default", "conversation")
        assert scope.expires_at == NOW + timedelta(seconds=cap.DEFAULT_TTL_SECONDS)

    def test_a_tampered_payload_does_not_verify(self, authority, run):
        prefix, payload, signature = authority.issue(run).split(".")
        other = cap.mint(
            replace(cap.verify(authority.issue(run), authority.secret, at=NOW), tenant="t2"), authority.secret
        )
        spliced = f"{prefix}.{other.split('.')[1]}.{signature}"
        with pytest.raises(CapabilityInvalid):
            cap.verify(spliced, authority.secret, at=NOW)
        assert payload != other.split(".")[1]

    def test_another_hosts_secret_does_not_verify(self, authority, run):
        with pytest.raises(CapabilityInvalid):
            cap.verify(authority.issue(run), b"1" * 32, at=NOW)

    def test_no_secret_fails_closed(self, authority, run):
        with pytest.raises(CapabilityInvalid):
            cap.verify(authority.issue(run), b"", at=NOW)

    def test_a_launcher_token_is_not_a_capability(self, authority):
        with pytest.raises(CapabilityInvalid):
            cap.verify("ragbits1.eyJhIjoxfQ.c2ln", authority.secret, at=NOW)

    def test_expiry_is_its_own_answer(self, authority, run):
        token = authority.issue(run)
        later = NOW + timedelta(seconds=cap.DEFAULT_TTL_SECONDS + cap.LEEWAY_SECONDS + 1)
        with pytest.raises(CapabilityExpired):
            cap.verify(token, authority.secret, at=later)

    def test_an_absurd_lifetime_is_refused_however_it_is_signed(self, authority, run):
        scope = cap.verify(authority.issue(run), authority.secret, at=NOW)
        forever = cap.mint(replace(scope, expires_at=NOW + timedelta(days=365)), authority.secret)
        with pytest.raises(CapabilityInvalid):
            cap.verify(forever, authority.secret, at=NOW)

    def test_claims_of_the_wrong_shape_are_refused(self):
        """A shared secret puts every replica in the trust set, so verified claims are still
        type-checked before anything built from them reaches the store."""
        assert SessionScope.from_claims(_claims()).conversation_id == "c"
        for broken in (
            {"project": "p"},
            {**_claims(), "generation": "1"},
            {**_claims(), "generation": True},
            {**_claims(), "generation": -1},
            {**_claims(), "tenant": ""},
            {**_claims(), "principal": ""},
            {**_claims(), "run": None},
        ):
            with pytest.raises(CapabilityInvalid):
                SessionScope.from_claims(broken)

    def test_require_refuses_a_named_identifier_that_is_not_the_scopes(self, authority, run):
        scope = cap.verify(authority.issue(run), authority.secret, at=NOW)
        scope.require(tenant="t1", conversation_id="c1", project=None)  # agreeing, and unspecified
        with pytest.raises(ScopeViolation):
            scope.require(conversation_id="c2")
        with pytest.raises(ScopeViolation):
            scope.require(tenant="t2")

    def test_describe_carries_no_principal_and_no_secret(self, authority, run):
        described = cap.verify(authority.issue(run), authority.secret, at=NOW).describe()
        assert "principal" not in described and "alice" not in described.values()

    def test_bearer_requires_the_scheme(self):
        assert cap.bearer({"authorization": "Bearer abc"}) == "abc"
        for headers in ({}, {"authorization": "abc"}, {"authorization": "Bearer "}, None):
            with pytest.raises(CapabilityInvalid):
                cap.bearer(headers)

    def test_a_short_shared_secret_is_a_boot_error(self):
        with pytest.raises(ValueError):
            cap.secret_from_env({cap.SECRET_ENV: "00" * 8})
        assert cap.secret_from_env({}) is None
        assert cap.secret_from_env({cap.SECRET_ENV: "ab" * 32}) == bytes.fromhex("ab" * 32)


def _claims() -> dict:
    return {
        "project": "p",
        "tenant": "t",
        "principal": None,
        "conversation": "c",
        "run": "r",
        "generation": 1,
        "revision": "default",
        "mode": "pooled",
        "iat": int(NOW.timestamp()),
        "exp": int(NOW.timestamp()) + 60,
    }


# --- revalidation ------------------------------------------------------------------------------


class TestRevalidation:
    def test_a_live_run_is_honoured(self, authority, token, run):
        scope, reconciled = authority.revalidate(token)
        assert reconciled.run_id == run.run_id and scope.conversation_id == "c1"

    def test_a_released_run_loses_its_capability(self, authority, db, token):
        hs.release_run(db, "run-1")
        with pytest.raises(CapabilityRevoked):
            authority.revalidate(token)

    def test_erasure_revokes_a_live_capability(self, authority, db, token):
        with db.write_sync(hs.HOST.module_id) as txn:
            hs.revoke_conversation_in(txn, "t1", "c1")
        with pytest.raises(CapabilityRevoked):
            authority.revalidate(token)

    def test_an_operator_revocation_is_honoured_immediately(self, authority, db, token):
        hs.revoke_capability(db, "run-1", hs.REVOKED_OPERATOR)
        with pytest.raises(CapabilityRevoked):
            authority.revalidate(token)

    def test_a_run_the_host_never_admitted_looks_like_a_forgery(self, authority, run):
        with pytest.raises(CapabilityInvalid):
            authority.revalidate(forge(authority, run, run_id="run-guessed"))

    @pytest.mark.parametrize(
        "field, value",
        [
            ("project", "other-project"),
            ("tenant", "t2"),
            ("principal", "mallory"),
            ("conversation_id", "c2"),
            ("revision", "canary"),
            ("mode", "pooled"),
        ],
    )
    def test_a_signed_claim_that_disagrees_with_the_run_record_loses(self, authority, run, field, value):
        with pytest.raises(CapabilityInvalid):
            authority.revalidate(forge(authority, run, **{field: value}))

    def test_a_replaced_generation_is_fenced_rather_than_called_invalid(self, authority, run):
        with pytest.raises(StaleGeneration):
            authority.revalidate(forge(authority, run, generation=0))
        with pytest.raises(StaleGeneration):
            authority.revalidate(forge(authority, run, generation=2))

    def test_an_erased_conversation_stops_a_capability_whose_run_is_still_live(self, authority, db, token):
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            row = txn.get(CONVERSATIONS, ("t1", "c1"))
            txn.put(CONVERSATIONS, ("t1", "c1"), {**row, "status": "deleted"})
        with pytest.raises(ConversationErased):
            authority.revalidate(token)

    def test_another_users_conversation_is_not_permitted(self, authority, db):
        seed_conversation(db, "t1", "c9", owner="bob", events=2)
        intruder = hs.admit_run(db, a_run(run_id="run-9", conversation_id="c9", principal="mallory"))
        with pytest.raises(NotPermitted):
            authority.revalidate(authority.issue(intruder))

    def test_a_write_needs_more_than_a_read(self, authority, db):
        seed_conversation(db, "t1", "c8", owner="bob")
        reader = hs.admit_run(db, a_run(run_id="run-8", conversation_id="c8", principal="bob"))
        token = authority.issue(reader)
        authority.revalidate(token, required=Permission.WRITE)

        def read_only(view, scope):
            return Permission.READ

        limited = SessionAuthority(db, secret=authority.secret, permissions=read_only, clock=lambda: NOW)
        limited.revalidate(token, required=Permission.READ)
        with pytest.raises(NotPermitted):
            limited.revalidate(token, required=Permission.WRITE)

    def test_issuing_against_a_dead_run_is_refused_at_the_source(self, authority, db, run):
        hs.release_run(db, "run-1")
        with pytest.raises(hs.RunNotAdmitted):
            authority.issue(run)

    def test_renewal_is_host_initiated_and_bounded(self, authority, token):
        renewed = cap.verify(authority.renew(token), authority.secret, at=NOW)
        assert renewed.expires_at == NOW + timedelta(seconds=cap.DEFAULT_TTL_SECONDS)
        far = cap.verify(authority.renew(token, ttl_seconds=10**6), authority.secret, at=NOW)
        assert far.expires_at == NOW + timedelta(seconds=cap.MAX_TTL_SECONDS)

    def test_an_anonymous_conversation_is_not_reachable_by_a_named_principal(self, authority, db):
        seed_conversation(db, "t1", "c7", owner=None)
        named = hs.admit_run(db, a_run(run_id="run-7", conversation_id="c7", principal="mallory"))
        with pytest.raises(NotPermitted):
            authority.revalidate(authority.issue(named))
        anonymous = hs.admit_run(db, a_run(run_id="run-7b", conversation_id="c7", principal=None))
        assert authority.revalidate(authority.issue(anonymous))[1].run_id == "run-7b"

    def test_permission_default_allows_the_first_turn_of_a_new_conversation(self, db):
        with db.read() as view:
            scope = SessionScope(
                project="travel",
                tenant="t1",
                principal="alice",
                conversation_id="brand-new",
                run_id="run-x",
                generation=1,
                revision="default",
                mode="pooled",
                issued_at=NOW,
                expires_at=NOW,
            )
            assert owner_only_permission(view, scope) is Permission.WRITE


# --- the bounded operations ----------------------------------------------------------------------


class TestOperations:
    def test_history_pages_and_never_leaves_the_conversation(self, authority, db, session):
        seed_conversation(db, "t1", "other", owner="alice", events=4)
        first = session.history(limit=2)
        assert [e["seq"] for e in first.events] == [0, 1] and first.cursor == 1
        second = session.history(after_seq=first.cursor, limit=2)
        assert [e["seq"] for e in second.events] == [2, 3]
        last = session.history(after_seq=3, limit=2)
        assert [e["seq"] for e in last.events] == [4] and last.exhausted
        assert all(e["event"]["type"] == "text" for e in first.events)

    def test_page_size_is_clamped_not_refused(self, authority, session):
        assert session.history(limit=10**9).page_size == authority.max_page_size
        assert session.history().page_size == min(DEFAULT_PAGE_SIZE, authority.max_page_size)
        for bad in (0, -1, "20", True):
            with pytest.raises(BadRequest):
                session.history(limit=bad)

    def test_a_cursor_from_elsewhere_stays_inside_this_conversation(self, authority, db, session):
        seed_conversation(db, "t2", "c1", owner="alice", events=9)
        page = session.history(after_seq=1)
        assert [e["seq"] for e in page.events] == [2, 3, 4]

    def test_continuation_carries_what_the_sdk_needs_and_not_the_owner(self, session):
        state = session.continuation()
        assert state.sdk == "claude" and state.provider_session_id == "sess-1" and state.exists
        assert state.next_turn_index == 3 and state.adapter_state == {"cursor": 7}
        assert not hasattr(state, "user_id") and "user_id" not in state.as_wire()

    def test_memory_is_conversation_scoped(self, authority, db, session):
        journal = MemoryJournalStore(db)
        journal.append_checkpoint("t1", "c1", b'[{"fact": "likes trains"}]')
        journal.append_entry("t1", "c1", b'[{"fact": "hates flying"}]')
        journal.append_entry("t2", "c1", b'[{"fact": "another tenant"}]')
        view = session.memory()
        assert view.entries == [{"fact": "likes trains"}, {"fact": "hates flying"}]
        assert view.head_seq == 1

    def test_commit_status_is_unknown_until_the_host_decides(self, authority, db, session):
        assert session.commit_status("nope").status == hs.COMMIT_UNKNOWN
        record = {"turn": 1}
        digest = hs.payload_digest(record)
        commit_id = hs.derive_commit_id("run-1", digest)
        hs.commit_once(db, run_id="run-1", commit_id=commit_id, digest=digest, body=lambda txn: {"messages": 2})
        outcome = session.commit_status(commit_id)
        assert outcome.committed and outcome.outcome == {"messages": 2} and outcome.decided

    def test_a_commit_ids_outcome_is_not_readable_from_another_run(self, authority, db, session):
        seed_conversation(db, "t1", "c5", owner="alice")
        other = hs.admit_run(db, a_run(run_id="run-5", conversation_id="c5"))
        digest = hs.payload_digest({"turn": 1})
        commit_id = hs.derive_commit_id("run-5", digest)
        hs.commit_once(db, run_id="run-5", commit_id=commit_id, digest=digest, body=lambda txn: {"ok": True})
        assert session.commit_status(commit_id).status == hs.COMMIT_UNKNOWN
        assert authority.open(authority.issue(other)).commit_status(commit_id).committed

    def test_commit_binds_the_id_to_the_payload_and_repeats_are_free(self, db, authority, run):
        written: list[dict] = []

        def pipeline(txn, scope, record):
            written.append(record)
            return {"saved": True}

        host = SessionAuthority(db, secret=authority.secret, commit_pipeline=pipeline, clock=lambda: NOW)
        session = host.open(host.issue(run))
        first = session.commit({"turn": 1})
        again = session.commit({"turn": 1})
        assert first.committed and again.commit_id == first.commit_id and len(written) == 1
        with pytest.raises(CommitConflict):
            session.commit({"turn": 2}, commit_id=first.commit_id)

    def test_commit_is_refused_when_no_pipeline_is_installed(self, session):
        with pytest.raises(UnsupportedOperation):
            session.commit({"turn": 1})
        with pytest.raises(UnsupportedOperation):
            session.checkpoint([{"uuid": "a"}])
        with pytest.raises(UnsupportedOperation):
            session.emit({"type": "text"})

    def test_a_commit_on_a_revoked_run_is_refused(self, db, authority, run):
        host = SessionAuthority(db, secret=authority.secret, commit_pipeline=lambda *a: {}, clock=lambda: NOW)
        session = host.open(host.issue(run))
        hs.release_run(db, "run-1")
        with pytest.raises(CapabilityRevoked):
            session.commit({"turn": 1})


class TestFiles:
    def test_bytes_are_reachable_only_through_this_conversations_link(self, authority, db, session):
        store = RecordBlobStore(db)
        mine = store.put(b"mine", "text/plain", tenant_id="t1")
        theirs = store.put(b"theirs", "text/plain", tenant_id="t1")
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            record_blob_refs(txn, "t1", "c1", [mine], link=True)
            # Merely *mentioned* here, and linked to a conversation this capability cannot name.
            record_blob_refs(txn, "t1", "c1", [theirs], link=False)
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c-other")) as txn:
            record_blob_refs(txn, "t1", "c-other", [theirs], link=True)
        assert session.files_get(mine).data == b"mine"
        with pytest.raises(NotFound):
            session.files_get(theirs)

    def test_put_stores_and_links_in_one_operation(self, authority, session):
        ref = session.files_put(b"attachment", "text/plain")
        assert session.files_get(ref).data == b"attachment"
        assert session.files_reference(ref) == ref

    def test_reference_does_not_acquire_a_grant(self, authority, db, session):
        elsewhere = RecordBlobStore(db).put(b"elsewhere", "text/plain", tenant_id="t1")
        with pytest.raises(NotFound):
            session.files_reference(elsewhere)

    def test_uploads_are_capped(self, db, authority, run):
        small = SessionAuthority(
            db, secret=authority.secret, blobs=RecordBlobStore(db), max_file_bytes=8, clock=lambda: NOW
        )
        session = small.open(small.issue(run))
        assert session.files_put(b"12345678", "text/plain")
        with pytest.raises(PayloadTooLarge):
            session.files_put(b"123456789", "text/plain")

    def test_a_ref_that_is_not_one_is_refused_before_any_lookup(self, session):
        for bad in ("../../etc/passwd", "", "http://elsewhere/x", 7):
            with pytest.raises(BadRequest):
                session.files_get(bad)

    def test_an_erasure_between_the_check_and_the_write_does_not_leave_a_link(self, authority, db, session):
        """The link is written under a transaction that re-reads the revocation, so the pair is
        atomic the way the turn's commit is."""
        ref = session.files_put(b"first", "text/plain")
        with db.write_sync(hs.HOST.module_id) as txn:
            hs.revoke_conversation_in(txn, "t1", "c1")
        with pytest.raises(CapabilityRevoked):
            session.files_reference(ref)

    def test_files_need_a_store(self, db, authority, run):
        bare = SessionAuthority(db, secret=authority.secret, clock=lambda: NOW)
        with pytest.raises(UnsupportedOperation):
            bare.open(bare.issue(run)).files_put(b"x", "text/plain")


class TestSurface:
    """The negative space: what a capability deliberately cannot express."""

    def test_no_operation_takes_a_scope_argument(self):
        import inspect

        forbidden = {"tenant", "tenant_id", "conversation", "conversation_id", "project", "run_id", "principal"}
        for name in (
            "history",
            "continuation",
            "memory",
            "commit_status",
            "commit",
            "checkpoint",
            "checkpoint_load",
            "checkpoint_subkeys",
            "emit",
        ):
            parameters = set(inspect.signature(getattr(ConversationSession, name)).parameters)
            assert not (parameters & forbidden), f"{name} lets a caller name another scope"

    def test_the_operation_table_offers_no_enumeration(self):
        assert not any(op.startswith(("list", "conversations", "tenants", "search")) for op in OPERATIONS)
        for absent in ("execute", "sql", "query", "table", "write_view", "database", "erase", "share"):
            assert not hasattr(ConversationSession, absent)

    def test_a_session_exposes_no_credential(self, session, authority):
        public = {name for name in dir(session) if not name.startswith("_")}
        assert public == {
            "scope",
            "history",
            "continuation",
            "memory",
            "commit_status",
            "commit",
            "checkpoint",
            "checkpoint_load",
            "checkpoint_subkeys",
            "emit",
            "files_get",
            "files_open",
            "files_put",
            "files_put_stream",
            "files_reference",
        }
        assert not any(isinstance(getattr(session, name, None), Database) for name in public)

    def test_every_operation_revalidates(self, authority, db, session):
        """Not "the session was opened once": each call re-decides."""
        hs.release_run(db, "run-1")
        for call in (
            session.history,
            session.continuation,
            session.memory,
            lambda: session.commit_status("x"),
            lambda: session.files_put(b"x", "text/plain"),
            lambda: session.files_put_stream([b"x"], "text/plain"),
            lambda: session.files_get("blob://" + "0" * 64),
            lambda: session.files_open("blob://" + "0" * 64),
            lambda: session.checkpoint([]),
            lambda: session.checkpoint_load("claude_session"),
            lambda: session.checkpoint_subkeys("claude_session"),
            lambda: session.emit({}),
            lambda: session.commit({}),
        ):
            with pytest.raises(CapabilityRevoked):
                call()
        with pytest.raises(CapabilityRevoked):
            session.scope

    def test_every_refusal_is_decodable(self):
        for code, cls in BY_CODE.items():
            assert cls.code == code and issubclass(cls, SessionError)
            assert 400 <= cls.status < 600


# --- the transports ------------------------------------------------------------------------------


@pytest.fixture
def short_tmp_path():
    """A temp dir short enough to bind a Unix socket in: ``sun_path`` holds about 104 bytes on macOS,
    and pytest's ``tmp_path`` under ``/private/var/folders/...`` is longer than that."""
    directory = Path(tempfile.mkdtemp(prefix="rb2-", dir="/tmp"))
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


class TestUnixSocket:
    def test_the_socket_and_its_directory_are_closed_to_other_users(self, short_tmp_path):
        path = short_tmp_path / "run" / "session.sock"
        sock = unix_socket_listener(path)
        try:
            assert stat.S_IMODE(path.lstat().st_mode) == SOCKET_MODE
            assert stat.S_IMODE(path.parent.stat().st_mode) == SOCKET_DIR_MODE
            assert not path.lstat().st_mode & stat.S_IRWXO
            assert socket_is_private(path)
        finally:
            sock.close()
            path.unlink(missing_ok=True)

    def test_a_stale_socket_is_replaced_but_a_regular_file_is_not(self, short_tmp_path):
        path = short_tmp_path / "session.sock"
        first = unix_socket_listener(path)
        first.close()
        second = unix_socket_listener(path)  # the crashed host's socket file is still there
        second.close()
        path.unlink(missing_ok=True)
        path.write_text("not a socket")
        with pytest.raises(ValueError):
            unix_socket_listener(path)
        assert path.read_text() == "not a socket"

    def test_socket_is_private_is_false_for_what_is_not_one(self, tmp_path):
        assert not socket_is_private(tmp_path / "absent.sock")
        (tmp_path / "plain").write_text("x")
        assert not socket_is_private(tmp_path / "plain")


class TestTransportPolicy:
    def _request(self, scheme: str, headers: dict | None = None):
        raw = [(k.encode(), v.encode()) for k, v in (headers or {}).items()]
        from starlette.requests import Request

        return Request(
            {
                "type": "http",
                "method": "POST",
                "scheme": scheme,
                "path": "/ragbits/session/v1/history",
                "headers": raw,
                "query_string": b"",
                "server": ("host", 443),
            }
        )

    def test_a_unix_socket_needs_no_tls(self):
        TransportPolicy(transport=Transport.UNIX_SOCKET).check(self._request("http"))

    def test_a_network_binding_refuses_plaintext(self):
        policy = TransportPolicy(transport=Transport.NETWORK)
        policy.check(self._request("https"))
        with pytest.raises(InsecureTransport):
            policy.check(self._request("http"))

    def test_a_forwarded_scheme_counts_only_when_the_proxy_is_trusted(self):
        headers = {"x-forwarded-proto": "https"}
        with pytest.raises(InsecureTransport):
            TransportPolicy(transport=Transport.NETWORK).check(self._request("http", headers))
        TransportPolicy(transport=Transport.NETWORK, trust_forwarded_proto=True).check(self._request("http", headers))

    def test_plaintext_is_only_ever_explicit(self):
        TransportPolicy(transport=Transport.NETWORK, allow_plaintext=True).check(self._request("http"))


# --- end to end over the transport ----------------------------------------------------------------


@pytest.fixture
def app(authority: SessionAuthority) -> FastAPI:
    api = FastAPI()
    api.include_router(session_router(authority))
    return api


@pytest.fixture
def client(app: FastAPI, token: str) -> ConversationSessionClient:
    return ConversationSessionClient.over_asgi(app, token)


class TestOverTheWire:
    async def test_the_typed_client_serves_the_operations(self, client, db, authority):
        page = await client.history(limit=2)
        assert [e["seq"] for e in page.events] == [0, 1] and page.cursor == 1
        assert (await client.continuation()).sdk == "claude"
        assert (await client.memory()).entries == []
        ref = await client.files_put(b"hello", "text/plain")
        fetched = await client.files_get(ref)
        assert fetched.data == b"hello" and fetched.media_type.startswith("text/plain")
        assert (await client.commit_status("nothing")).status == hs.COMMIT_UNKNOWN
        await client.aclose()

    async def test_paging_walks_to_the_end(self, client):
        seen = [e["seq"] async for page in client.pages(limit=2) for e in page.events]
        assert seen == [0, 1, 2, 3, 4]
        await client.aclose()

    async def test_a_missing_or_forged_capability_is_refused_at_the_door(self, app, authority, run):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ragbits-host") as raw:
            unauthenticated = await raw.post("/ragbits/session/v1/history", json={})
            assert unauthenticated.status_code == 401
            assert unauthenticated.json()["error"]["code"] == "capability_invalid"
            forged = await raw.post(
                "/ragbits/session/v1/history",
                json={},
                headers={"authorization": "Bearer ragbits1c.abc.def"},
            )
            assert forged.status_code == 401

    async def test_a_revoked_capability_is_refused_over_the_wire_as_a_typed_error(self, client, db):
        hs.release_run(db, "run-1")
        with pytest.raises(CapabilityRevoked):
            await client.history()
        await client.aclose()

    async def test_a_replaced_generation_reaches_the_runtime_as_stale_generation(self, app, authority, run):
        stale = forge(authority, run, generation=0)
        async with ConversationSessionClient.over_asgi(app, stale) as runtime:
            with pytest.raises(StaleGeneration):
                await runtime.continuation()

    async def test_an_unknown_operation_is_not_a_hint(self, client):
        with pytest.raises(BadRequest):
            await client._json("conversations.list", {})
        # A traversal normalises out of the router's prefix before the host sees it, so the app
        # answers 404 rather than the register route: still a refusal, still no hint.
        with pytest.raises(SessionError):
            await client._json("../../ragbits/runtime/register", {})
        await client.aclose()

    async def test_the_url_names_no_conversation(self, client):
        assert "c1" not in f"{client._prefix}/history" and "t1" not in client._prefix
        await client.aclose()

    async def test_the_client_refuses_a_plaintext_network_url(self):
        with pytest.raises(ValueError):
            ConversationSessionClient.over_network("http://host.internal", "tok")
        built = ConversationSessionClient.over_network("https://host.internal", "tok")
        assert built is not None
        await built.aclose()
        allowed = ConversationSessionClient.over_network("http://localhost:9", "tok", allow_plaintext=True)
        await allowed.aclose()

    async def test_a_body_over_the_transport_cap_is_refused_before_it_is_read(self, authority, token):
        api = FastAPI()
        api.include_router(session_router(authority, policy=TransportPolicy(max_body_bytes=16)))
        async with ConversationSessionClient.over_asgi(api, token) as runtime:
            with pytest.raises(PayloadTooLarge):
                await runtime.files_put(b"x" * 64, "text/plain")
