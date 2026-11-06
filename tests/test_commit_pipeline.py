"""The host-owned commit pipeline (ADR 0127 §4 step 5, T09).

Two claims, and everything below is one of them:

1. **One commit records the whole turn.** History, continuation (the memory journal and the
   provider session), the extensions' in-commit policy output and the durable ``committed`` row
   are one transaction — present together or absent together, never half of each.
2. **Nothing can report a turn it did not save.** A refusing persistence policy, a malformed
   record, a withdrawn share, an erased conversation, a stale claim and a store that fails each
   produce an explicit outcome, and none of them is ``committed``.

Every case runs against every record backend through ``storage_db``: what a commit promises is
a storage guarantee, so it is asserted where the storage is, not over a transport that only
carries it.
"""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from rb2.core.persistence import PersistencePolicyError, TurnRecord
from rb2.core.store import AguiStore, Permission
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, CORE, CORE_SCHEMA, MEMORY_JOURNAL, TURNS
from rb2.host import capability as cap
from rb2.host.commit_pipeline import (
    REFUSED_ERASED,
    REFUSED_MALFORMED,
    REFUSED_PERMISSION,
    REFUSED_POLICY,
    REFUSED_RESERVED_KEY,
    REFUSED_TOO_MANY_EVENTS,
    HostCommitPipeline,
    PipelineMisuse,
    TurnCommit,
    TurnMemory,
)
from rb2.host.errors import CapabilityRevoked, CommitConflict, UnsupportedOperation
from rb2.host.commit_pipeline import REFUSED_POLICY, HostCommitPipeline
from rb2.db import Context, Database, apply_schemas

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

NOW = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)
LEAKED = "deploy with ghp_" + "a" * 36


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


def seed_conversation(db: Database, tenant: str = "t1", conversation_id: str = "c1", *, owner: str | None) -> None:
    with db.write_sync(CORE.module_id, replicate=Context(tenant, conversation_id)) as txn:
        txn.put(
            CONVERSATIONS,
            (tenant, conversation_id),
            {
                "sdk": "agui",
                "status": "active",
                "title": None,
                "provider_session_id": None,
                "user_id": owner,
                "created_at": NOW,
                "updated_at": NOW,
                "metadata": None,
            },
        )


def a_record(**overrides) -> dict:
    record = {
        "events": [{"type": "TEXT_MESSAGE_CONTENT", "delta": "hello"}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "llm_calls": [{"provider": "anthropic", "model": "claude-opus-5", "input_tokens": 10}],
        "provider": "anthropic",
        "model": "claude-opus-5",
        "channel": "web",
        "title": "a trip",
        "status": "completed",
        "user_text": "hi",
        "sdk": "agui",
        "memory": {
            "kind": "adapter_cut",
            "full": b64(json.dumps([{"role": "user", "content": "hi"}]).encode()),
            "entries": [b64(json.dumps([{"role": "user", "content": "hi"}]).encode())],
            "sdk": "agui",
            "version": "1",
            "base_seq": None,
        },
    }
    record.update(overrides)
    return record


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


@pytest.fixture
def pipeline(db: Database) -> HostCommitPipeline:
    return HostCommitPipeline(db)


@pytest.fixture
def authority(db: Database, pipeline: HostCommitPipeline) -> SessionAuthority:
    return SessionAuthority(db, secret=b"0" * 32, commit_pipeline=pipeline, clock=lambda: NOW)


@pytest.fixture
def run(db: Database) -> hs.RunRecord:
    seed_conversation(db, owner="alice")
    return hs.admit_run(db, a_run())


@pytest.fixture
def session(authority: SessionAuthority, run: hs.RunRecord):
    return authority.open(authority.issue(run))


def stored_events(db: Database, tenant: str = "t1", conversation_id: str = "c1") -> list[dict]:
    with db.read() as view:
        return [row for _, row in view.prefix(AGUI_EVENTS, tenant, conversation_id)]


def journal_rows(db: Database, tenant: str = "t1", conversation_id: str = "c1") -> list[dict]:
    with db.read() as view:
        return [row for _, row in view.prefix(MEMORY_JOURNAL, tenant, conversation_id)]


def conversation(db: Database, tenant: str = "t1", conversation_id: str = "c1") -> dict | None:
    with db.read() as view:
        return view.get(CONVERSATIONS, (tenant, conversation_id))


# --- the record a runtime may submit -----------------------------------------------------------


class TestRecord:
    def test_identity_is_not_the_runtime_s_to_assert(self):
        """Refused, not ignored: a silently dropped ``tenant`` would let a runtime believe it had
        written somewhere it had not."""
        for key in ("tenant", "conversation_id", "run_id", "user_id", "generation", "turn_index"):
            with pytest.raises(hs.CommitRefused) as caught:
                TurnCommit.from_wire(a_record(**{key: "anything"}))
            assert caught.value.reason == REFUSED_RESERVED_KEY

    @pytest.mark.parametrize(
        "record",
        [
            {"events": "not a list"},
            {"events": ["not a dict"]},
            {"llm_calls": {"not": "a list"}},
            {"usage": []},
            {"status": "deleted"},
            {"status": "whatever"},
            {"title": 7},
            {"blob_refs": [7]},
            {"memory": {"kind": "unheard_of"}},
            {"memory": {"kind": "rewritten"}},
            {"memory": {"kind": "adapter_cut", "full": "AA=="}},
            {"memory": {"kind": "none", "reason": "made_up"}},
            {"memory": {"kind": "app_cut", "full": "not base64!"}},
            {"memory": {"kind": "app_cut", "full": "AA==", "base_seq": -1}},
        ],
    )
    def test_a_malformed_record_is_refused_before_anything_is_written(self, record):
        with pytest.raises(hs.CommitRefused):
            TurnCommit.from_wire(a_record(**record))

    def test_an_unbounded_event_log_is_refused(self):
        with pytest.raises(hs.CommitRefused) as caught:
            TurnCommit.from_wire(a_record(events=[{"type": "x"}] * 11), max_events=10)
        assert caught.value.reason == REFUSED_TOO_MANY_EVENTS

    def test_the_wire_form_round_trips(self):
        turn = TurnCommit.from_wire(a_record())
        assert TurnCommit.from_wire(turn.as_wire()) == turn

    def test_memory_round_trips_through_base64(self):
        memory = TurnMemory.from_wire(a_record()["memory"])
        assert TurnMemory.from_wire(memory.as_wire()) == memory
        assert memory.outcome().entries == memory.entries

    def test_erasure_is_not_a_status_a_turn_can_assert(self):
        with pytest.raises(hs.CommitRefused) as caught:
            TurnCommit.from_wire(a_record(status="deleted"))
        assert caught.value.reason == REFUSED_MALFORMED


# --- one commit, one turn ----------------------------------------------------------------------


class TestOneCommit:
    def test_history_continuation_policy_output_and_status_land_together(self, db, session, run):
        hooks = Recorder()
        session._authority.commit_pipeline = HostCommitPipeline(db, turn_hooks=[("notes", hooks)])
        outcome = session.commit(a_record())

        assert outcome.status == hs.COMMIT_COMMITTED
        assert outcome.outcome["turn_index"] == 0
        assert [row["event"]["delta"] for row in stored_events(db)] == ["hello"]
        assert conversation(db)["status"] == "completed"
        assert conversation(db)["title"] == "a trip"
        assert len(journal_rows(db)) == 1
        assert hooks.calls == [(0, "t1", "c1")]
        with db.read() as view:
            assert view.prefix(TURNS, "t1", "c1")  # the usage row is in the same transaction
            assert hs.commit_status_in(view, run.run_id, outcome.commit_id).committed

    def test_hooks_see_the_tools_the_turn_called(self, db, session):
        hooks = Recorder()
        session._authority.commit_pipeline = HostCommitPipeline(db, turn_hooks=[("notes", hooks)])
        events = [
            {"type": "TOOL_CALL_START", "toolCallId": "1", "toolCallName": "search"},
            {"type": "TOOL_CALL_END", "toolCallId": "1"},
            {"type": "TOOL_CALL_START", "toolCallId": "2", "toolCallName": "skill_query"},
            {"type": "TEXT_MESSAGE_CONTENT", "delta": "found"},
        ]
        session.commit(a_record(events=events))
        assert hooks.tools == [("search", "skill_query")]

    def test_a_second_turn_takes_the_next_index(self, db, session):
        session.commit(a_record())
        second = session.commit(a_record(user_text="again", events=[{"type": "TEXT_MESSAGE_CONTENT", "delta": "two"}]))
        assert second.outcome["turn_index"] == 1
        assert len(stored_events(db)) == 2

    def test_a_first_turn_creates_the_conversation_for_its_principal(self, db, authority):
        """No row yet is the first turn of a new conversation: the run was admitted for it."""
        run = hs.admit_run(db, a_run("run-2", conversation_id="fresh"))
        session = authority.open(authority.issue(run))
        assert session.commit(a_record()).committed
        assert conversation(db, conversation_id="fresh")["user_id"] == "alice"

    def test_the_outcome_names_what_was_written(self, db, session):
        outcome = session.commit(a_record())
        assert outcome.outcome["events"] == 1
        assert outcome.outcome["memory"] == "entry"
        assert outcome.outcome["status"] == "completed"
        assert outcome.outcome["redacted"] is True

    def test_a_host_with_no_pipeline_refuses_rather_than_improvising(self, db, run):
        bare = SessionAuthority(db, secret=b"0" * 32, clock=lambda: NOW)
        with pytest.raises(UnsupportedOperation):
            bare.open(bare.issue(run)).commit(a_record())


# --- the runtime never persists; the host does -------------------------------------------------


class TestHostPolicy:
    def test_the_event_log_is_redacted_by_the_host(self, db, session):
        """A runtime cannot opt out of ADR 0057 by preparing its own record."""
        session.commit(a_record(events=[{"type": "TEXT_MESSAGE_CONTENT", "delta": LEAKED}]))
        (stored,) = stored_events(db)
        assert "ghp_" not in stored["event"]["delta"]

    def test_memory_is_not_redacted(self, db, session):
        """The prompt-cache guarantee: the log is read by people, memory by the model."""
        payload = json.dumps([{"role": "user", "content": LEAKED}]).encode()
        session.commit(a_record(memory={"kind": "rewritten", "full": b64(payload), "sdk": "agui", "version": "1"}))
        (row,) = journal_rows(db)
        assert LEAKED.encode() in bytes(row["payload"])

    def test_memory_is_encrypted_with_a_key_the_runtime_does_not_hold(self, db, authority, session):
        session._authority.commit_pipeline = HostCommitPipeline(db, memory_cipher=Rot())
        payload = json.dumps([{"role": "user", "content": "plain"}]).encode()
        session.commit(a_record(memory={"kind": "rewritten", "full": b64(payload), "sdk": "agui", "version": "1"}))
        (row,) = journal_rows(db)
        assert b"plain" not in bytes(row["payload"])
        assert MemoryJournalStore(db, Rot()).materialize("t1", "c1")[0] == payload

    def test_a_self_managed_turn_records_only_the_session_to_resume_from(self, db, session):
        session.commit(a_record(memory={"kind": "self_managed", "session_id": "sess-9"}))
        assert conversation(db)["provider_session_id"] == "sess-9"
        assert journal_rows(db) == []

    def test_a_moved_journal_head_falls_back_to_a_checkpoint(self, db, session):
        """A concurrent turn landed while this one ran: appending would concatenate against the
        wrong base, so the whole state is written instead."""
        MemoryJournalStore(db).append_checkpoint("t1", "c1", json.dumps([{"role": "user"}]).encode(), "agui", "1")
        outcome = session.commit(a_record())  # base_seq=None, but the head is 0
        assert outcome.outcome["memory"] == "checkpoint"

    def test_an_app_cut_appends_only_the_suffix_it_added(self, db, session):
        prior = [{"role": "user", "content": "hi"}]
        full = prior + [{"role": "assistant", "content": "hello"}]
        outcome = session.commit(
            a_record(
                memory={
                    "kind": "app_cut",
                    "full": b64(json.dumps(full).encode()),
                    "prior": b64(json.dumps(prior).encode()),
                    "sdk": "agui",
                    "version": "1",
                }
            )
        )
        assert outcome.outcome["memory"] == "entry"
        assert json.loads(bytes(journal_rows(db)[0]["payload"])) == [full[1]]

    def test_extension_in_commit_hooks_stay_server_side_and_share_the_turn(self, db, session):
        """A hook that raises aborts the whole commit: its writes and the turn's go together."""
        session._authority.commit_pipeline = HostCommitPipeline(db, turn_hooks=[("notes", Exploding())])
        outcome = session.commit(a_record())
        assert outcome.status == hs.COMMIT_FAILED
        assert stored_events(db) == []


# --- nothing reports a turn it did not save ----------------------------------------------------


class TestRefusals:
    def test_a_policy_that_refuses_refuses_the_turn(self, db, session):
        session._authority.commit_pipeline = HostCommitPipeline(db, policy=Refusing())
        outcome = session.commit(a_record())
        assert outcome.status == hs.COMMIT_REFUSED
        assert outcome.outcome["reason"] == REFUSED_POLICY
        assert stored_events(db) == []
        assert conversation(db)["status"] == "active"

    def test_a_malformed_record_is_a_durable_refusal(self, db, session, run):
        outcome = session.commit(a_record(status="deleted"))
        assert outcome.status == hs.COMMIT_REFUSED
        assert outcome.outcome["reason"] == REFUSED_MALFORMED
        with db.read() as view:
            assert hs.commit_status_in(view, run.run_id, outcome.commit_id).status == hs.COMMIT_REFUSED

    def test_write_access_withdrawn_mid_run_refuses_the_turn(self, db, session):
        """The share was revoked while the agent was streaming. Without the in-transaction
        re-check the turn lands in a transcript the writer can no longer see."""
        session._authority.commit_pipeline = HostCommitPipeline(db, permissions=lambda view, scope: Permission.NONE)
        outcome = session.commit(a_record())
        assert outcome.status == hs.COMMIT_REFUSED
        assert outcome.outcome["reason"] == REFUSED_PERMISSION
        assert stored_events(db) == []

    def test_a_conversation_erased_mid_run_is_not_resurrected(self, db, pipeline, run, authority):
        """Erased between the capability's revalidation and the write: the gravestone wins, and
        the refusal is recorded so the runtime is told rather than left guessing."""
        scope = cap.verify(authority.issue(run), authority.secret, at=NOW)
        with db.write_sync(CORE.module_id) as txn:
            row = txn.get(CONVERSATIONS, ("t1", "c1"))
            row["status"] = "deleted"
            txn.put(CONVERSATIONS, ("t1", "c1"), row)
        prepared = pipeline.prepare(scope, a_record())
        with pytest.raises(hs.CommitRefused) as caught:
            with db.write_sync(CORE.module_id) as txn:
                pipeline(txn, scope, prepared)
        assert caught.value.reason == REFUSED_ERASED

    def test_a_released_run_cannot_commit(self, db, authority, run):
        session = authority.open(authority.issue(run))
        hs.release_run(db, run.run_id)
        with pytest.raises(CapabilityRevoked):
            session.commit(a_record())
        assert stored_events(db) == []

    def test_a_stale_generation_is_fenced_inside_the_transaction(self, db, pipeline, authority, run):
        """The door already refuses it; this is the race where the fence lands after revalidation.
        Nothing is decided: a run that may not write may not record an outcome either."""
        scope = replace(cap.verify(authority.issue(run), authority.secret, at=NOW), generation=0)
        prepared = pipeline.prepare(scope, a_record())
        with pytest.raises(hs.RunNotAdmitted):
            with db.write_sync(CORE.module_id) as txn:
                pipeline(txn, scope, prepared)
        assert stored_events(db) == []

    def test_a_store_that_fails_records_failed_not_committed(self, db, session, run):
        session._authority.commit_pipeline = Exploding()
        outcome = session.commit(a_record())
        assert outcome.status == hs.COMMIT_FAILED
        assert not outcome.committed
        assert stored_events(db) == []
        with db.read() as view:
            assert hs.commit_status_in(view, run.run_id, outcome.commit_id).status == hs.COMMIT_FAILED

    def test_an_async_policy_is_awaited_outside_the_transaction(self, db, session):
        session._authority.commit_pipeline = HostCommitPipeline(db, policy=AsyncTitling())
        assert session.commit(a_record()).committed
        assert conversation(db)["title"] == "policy title"

    def test_a_policy_cannot_be_run_inside_the_transaction(self, db, pipeline, authority, run):
        """The two-phase split, enforced rather than documented: a pipeline with a policy that is
        handed a raw record inside a transaction refuses instead of calling out with one open."""
        with_policy = HostCommitPipeline(db, policy=AsyncTitling())
        scope = cap.verify(authority.issue(run), authority.secret, at=NOW)
        with pytest.raises(PipelineMisuse):
            with db.write_sync(CORE.module_id) as txn:
                with_policy(txn, scope, a_record())


# --- status before retry -----------------------------------------------------------------------


class TestLostAcknowledgements:
    def test_the_same_record_committed_twice_writes_one_turn(self, db, session):
        first = session.commit(a_record())
        second = session.commit(a_record())
        assert (first.commit_id, first.status) == (second.commit_id, second.status)
        assert len(stored_events(db)) == 1

    def test_a_retry_does_not_re_run_the_persistence_policy(self, db, session):
        counting = Counting()
        session._authority.commit_pipeline = HostCommitPipeline(db, policy=counting)
        session.commit(a_record())
        session.commit(a_record())
        assert counting.calls == 1

    def test_a_refusal_is_answered_from_the_record_on_retry(self, db, session):
        counting = Counting(refuse=True)
        session._authority.commit_pipeline = HostCommitPipeline(db, policy=counting)
        first = session.commit(a_record())
        second = session.commit(a_record())
        assert first.status == second.status == hs.COMMIT_REFUSED
        assert counting.calls == 1

    def test_commit_status_answers_the_runtime_that_lost_the_answer(self, session):
        outcome = session.commit(a_record())
        assert session.commit_status(outcome.commit_id).committed

    def test_an_unknown_commit_id_is_unknown_not_committed(self, session):
        assert session.commit_status("0" * 32).status == hs.COMMIT_UNKNOWN

    def test_one_id_over_two_different_records_is_a_conflict(self, session):
        outcome = session.commit(a_record())
        with pytest.raises(CommitConflict):
            session.commit(a_record(user_text="different"), commit_id=outcome.commit_id)

    def test_another_run_s_commit_is_not_readable(self, db, authority, session):
        outcome = session.commit(a_record())
        other = hs.admit_run(db, a_run("run-3", conversation_id="c2"))
        elsewhere = authority.open(authority.issue(other))
        assert elsewhere.commit_status(outcome.commit_id).status == hs.COMMIT_UNKNOWN


# --- the runtime's own store, untouched --------------------------------------------------------


class TestTheStoreSeam:
    def test_turn_in_writes_into_the_caller_s_transaction(self, db):
        """The seam the pipeline stands on: the turn's guards, none of its own transaction."""
        store = AguiStore(db, sdk="agui")
        seed_conversation(db, owner="alice")
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            with store.turn_in(txn, "t1", "c1", owner_user_id="alice"):
                store.append_events("t1", "c1", 0, "run-1", [{"type": "x"}])
            txn.put(
                CONVERSATIONS,
                ("t1", "other"),
                {
                    "sdk": "agui",
                    "status": "active",
                    "title": None,
                    "provider_session_id": None,
                    "user_id": "alice",
                    "created_at": NOW,
                    "updated_at": NOW,
                    "metadata": None,
                },
            )
        assert len(stored_events(db)) == 1
        assert conversation(db, conversation_id="other") is not None

    def test_turn_in_cannot_nest(self, db):
        store = AguiStore(db, sdk="agui")
        seed_conversation(db, owner="alice")
        with pytest.raises(RuntimeError):
            with db.write_sync(CORE.module_id) as txn:
                with store.turn_in(txn, "t1", "c1"):
                    with store.turn_in(txn, "t1", "c1"):
                        pass


# --- doubles ------------------------------------------------------------------------------------


class Recorder:
    """An extension whose ``in_commit`` hook writes inside the turn's transaction."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.tools: list[tuple[str, ...]] = []

    def in_commit(self, ctx, txn, turn_index) -> None:
        self.calls.append((turn_index, ctx.tenant_id, ctx.conversation_id))
        self.tools.append(ctx.tool_names)


class Exploding:
    """A hook — and, called directly, a pipeline — that fails the way a store outage does."""

    def in_commit(self, ctx, txn, turn_index) -> None:
        raise RuntimeError("the disk is gone")

    def __call__(self, txn, scope, record):
        raise RuntimeError("the disk is gone")


class Refusing:
    def prepare(self, record: TurnRecord) -> TurnRecord:
        raise PersistencePolicyError("no")


class Counting:
    def __init__(self, refuse: bool = False) -> None:
        self.calls = 0
        self.refuse = refuse

    def prepare(self, record: TurnRecord) -> TurnRecord:
        self.calls += 1
        if self.refuse:
            raise PersistencePolicyError("no")
        return record


class AsyncTitling:
    async def prepare(self, record: TurnRecord) -> TurnRecord:
        record.title = "policy title"
        return record


class Rot:
    """A cipher that is obviously not the identity, which is all the test needs of it."""

    def encrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)

    def decrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)
