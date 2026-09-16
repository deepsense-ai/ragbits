"""The fenced SDK checkpoint lifecycle (ADR 0127 §0.8, T10).

What these assert, in the order the acceptance criteria state them:

1. **every supported SDK checkpoint path survives an allowed resume and rejects a stale append** —
   the Claude transcript mirror and the journalled chunk, each read back by the run that wrote it,
   with deduplication, ordering, subagent subkeys and session rotation preserved exactly as the
   pre-host stores had them, and each refused once the run's fence is gone;
2. **cancellation and a host or runtime restart leave no falsely committed turn and no orphan
   state visible to an unrelated run** — a staged row is invisible to history and to any other
   run, a refused or failed commit leaves no continuation state behind, an abandoned run's fence
   is swept, and erasure covers staged rows.

The whole file runs against every record backend through the shared ``storage_db`` fixture: the
fence is a key shape and the promotion is a transaction, and both are backend contracts.
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from rb2.core.session_store import CheckpointSessionStore, RedbSessionStore, append_session_entries_in
from rb2.history import checkpoints as cp
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history.memory_journal import MemoryJournalStore, fold_chunks
from rb2.history.retention import erase_conversation, purge_conversation_data
from rb2.history.tables import CLAUDE_SESSIONS, CONVERSATIONS, CORE, CORE_SCHEMA, MEMORY_JOURNAL
from rb2.host.checkpoints import (
    ABANDONED,
    CANCELLED,
    CLAUDE_SESSION_KIND,
    COMMITTED,
    DEFAULT_POLICIES,
    DISCARD,
    FAILED,
    JOURNAL_KIND,
    PROMOTE,
    CheckpointCommitPipeline,
    CheckpointPolicy,
    HostCheckpoints,
    released_reason,
)
from rb2.host.errors import BadRequest, CapabilityRevoked, PayloadTooLarge, StaleGeneration, UnsupportedOperation
from rb2.host.commit_pipeline import REFUSED_POLICY, HostCommitPipeline
from rb2.db import Context, Database, apply_schemas

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

NOW = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)
KEY = {"session_id": "sess-1", "project_key": "proj"}


# --- fixtures -----------------------------------------------------------------------------------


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


def seed_conversation(db: Database, tenant: str = "t1", conversation_id: str = "c1") -> None:
    with db.write_sync(CORE.module_id, replicate=Context(tenant, conversation_id)) as txn:
        txn.put(
            CONVERSATIONS,
            (tenant, conversation_id),
            {
                "sdk": "claude",
                "status": "active",
                "title": "trip",
                "provider_session_id": "sess-1",
                "user_id": "alice",
                "created_at": NOW,
                "updated_at": NOW,
                "metadata": {},
            },
        )


class Turn:
    """A commit pipeline that writes one journal row — enough to see that the turn and the
    promotion share a transaction, and that a refusal rolls both back."""

    def __init__(self, *, refuse: str | None = None, explode: bool = False) -> None:
        self.refuse = refuse
        self.explode = explode
        self.calls = 0

    def prepare(self, scope, record):
        return record

    def __call__(self, txn, scope, prepared):
        self.calls += 1
        if self.refuse is not None:
            raise hs.CommitRefused(self.refuse)
        if self.explode:
            raise RuntimeError("the store fell over")
        txn.put(
            MEMORY_JOURNAL,
            (scope.tenant, scope.conversation_id, 0),
            {"kind": "entry", "sdk": "claude", "sdk_version": None, "payload": b"[]", "created_at": NOW},
        )
        return {"turn_index": 0}


@pytest.fixture
def checkpoints(db: Database) -> HostCheckpoints:
    return HostCheckpoints(db, journal=MemoryJournalStore(db), clock=lambda: NOW)


@pytest.fixture
def authority(db: Database, checkpoints: HostCheckpoints) -> SessionAuthority:
    return SessionAuthority(db, secret=b"0" * 32, checkpoints=checkpoints, clock=lambda: NOW)


@pytest.fixture
def run(db: Database) -> hs.RunRecord:
    seed_conversation(db)
    return hs.admit_run(db, a_run())


@pytest.fixture
def session(authority: SessionAuthority, run: hs.RunRecord):
    return authority.open(authority.issue(run))


def entry(uuid: str, text: str = "x", **key) -> dict:
    return {"kind": CLAUDE_SESSION_KIND, "key": {**KEY, **key}, "entry": {"uuid": uuid, "text": text}}


def chunk(items: list) -> str:
    return base64.b64encode(json.dumps(items).encode()).decode()


def durable(db: Database, session_id: str = "sess-1", subpath: str = "") -> list[dict]:
    with db.read() as view:
        return [row["entry"] for _, row in view.prefix(CLAUDE_SESSIONS, "t1", session_id, "proj", subpath)]


# --- what staging preserves ----------------------------------------------------------------------


class TestStaging:
    """The four properties a transcript depends on, at the staged grain."""

    def test_entries_keep_their_order_and_are_deduplicated_on_uuid(self, session, db):
        assert session.checkpoint([entry("a"), entry("b")]) == 2
        assert session.checkpoint([entry("b"), entry("c")]) == 1, "the re-sent entry keeps its first copy"
        assert [e["uuid"] for e in session.checkpoint_load(CLAUDE_SESSION_KIND, KEY)] == ["a", "b", "c"]

    def test_an_entry_without_a_uuid_is_always_appended(self, session):
        assert session.checkpoint([{"kind": CLAUDE_SESSION_KIND, "key": KEY, "entry": {"t": 1}}]) == 1
        assert session.checkpoint([{"kind": CLAUDE_SESSION_KIND, "key": KEY, "entry": {"t": 1}}]) == 1

    def test_a_subagent_stream_is_its_own_subkey(self, session):
        session.checkpoint([entry("a"), entry("s1", subpath="agents/x"), entry("b")])
        assert [e["uuid"] for e in session.checkpoint_load(CLAUDE_SESSION_KIND, KEY)] == ["a", "b"]
        sub = session.checkpoint_load(CLAUDE_SESSION_KIND, {**KEY, "subpath": "agents/x"})
        assert [e["uuid"] for e in sub] == ["s1"]
        assert session.checkpoint_subkeys(CLAUDE_SESSION_KIND, KEY) == ["agents/x"]

    def test_a_rotated_session_id_is_a_separate_stream_with_its_own_dedup(self, session):
        rotated = {"session_id": "sess-2", "project_key": "proj"}
        assert session.checkpoint([entry("a")]) == 1
        assert session.checkpoint([{"kind": CLAUDE_SESSION_KIND, "key": rotated, "entry": {"uuid": "a"}}]) == 1
        assert [e["uuid"] for e in session.checkpoint_load(CLAUDE_SESSION_KIND, rotated)] == ["a"]

    def test_a_journal_chunk_folds_onto_the_committed_memory(self, session, db):
        journal = MemoryJournalStore(db)
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            journal.append_entry("t1", "c1", json.dumps([{"role": "user"}]).encode(), txn=txn)
        assert session.checkpoint([{"kind": JOURNAL_KIND, "payload": chunk([{"role": "assistant"}])}]) == 1
        assert session.checkpoint_load(JOURNAL_KIND) == [{"role": "user"}, {"role": "assistant"}]

    def test_nothing_staged_is_visible_as_history(self, session, db):
        session.checkpoint([entry("a"), {"kind": JOURNAL_KIND, "payload": chunk([{"role": "user"}])}])
        with db.read() as view:
            assert view.prefix(CLAUDE_SESSIONS, "t1") == []
            assert view.prefix(MEMORY_JOURNAL, "t1", "c1") == []

    @pytest.mark.parametrize(
        "bad",
        [
            [{"kind": "invented"}],
            [{"kind": CLAUDE_SESSION_KIND, "key": KEY}],
            [{"kind": CLAUDE_SESSION_KIND, "key": {"project_key": "proj"}, "entry": {}}],
            [{"kind": CLAUDE_SESSION_KIND, "key": KEY, "entry": {}, "tenant": "t2"}],
            [{"kind": CLAUDE_SESSION_KIND, "key": KEY, "entry": {}, "run_id": "run-9"}],
            [{"kind": JOURNAL_KIND, "payload": "not base64 !!"}],
            [{"kind": JOURNAL_KIND, "payload": base64.b64encode(b"not json").decode()}],
            [{"kind": JOURNAL_KIND, "payload": chunk([]), "journal_kind": "invented"}],
            ["a string"],
        ],
    )
    def test_a_malformed_or_scope_asserting_entry_is_refused(self, session, bad):
        with pytest.raises(BadRequest):
            session.checkpoint(bad)

    def test_an_oversized_call_refuses_rather_than_truncating(self, session, monkeypatch):
        import rb2.host.checkpoints as module

        monkeypatch.setattr(module, "MAX_ENTRIES_PER_CALL", 2)
        with pytest.raises(PayloadTooLarge):
            session.checkpoint([entry("a"), entry("b"), entry("c")])

    def test_a_fence_is_bounded(self, session, monkeypatch):
        import rb2.host.checkpoints as module

        monkeypatch.setattr(module, "MAX_STAGED_PER_FENCE", 2)
        session.checkpoint([entry("a"), entry("b")])
        with pytest.raises(PayloadTooLarge):
            session.checkpoint([entry("c")])


# --- the fence ------------------------------------------------------------------------------------


class TestFence:
    """Who may write under, read from and settle a fence — and who may not."""

    def test_a_released_runs_child_task_is_refused(self, session, db):
        session.checkpoint([entry("a")])
        hs.release_run(db, "run-1")
        with pytest.raises(CapabilityRevoked):
            session.checkpoint([entry("late")])
        with pytest.raises(CapabilityRevoked):
            session.checkpoint_load(CLAUDE_SESSION_KIND, KEY)

    def test_a_replaced_generation_answers_stale_generation(self, db, authority):
        seed_conversation(db)
        old = hs.admit_run(db, a_run("run-old", generation=1, scope="dedicated-1"))
        session = authority.open(authority.issue(old))
        session.checkpoint([entry("a")])
        hs.admit_run(db, a_run("run-new", generation=2, scope="dedicated-1"))
        with db.write_sync(hs.HOST.module_id) as txn:
            hs.revoke_replaced_generations_in(txn, "dedicated-1", 2)
        with pytest.raises(StaleGeneration):
            session.checkpoint([entry("b")])

    def test_a_successor_cannot_see_its_predecessors_staged_rows(self, db, authority, run):
        session = authority.open(authority.issue(run))
        session.checkpoint([entry("a")])
        hs.release_run(db, "run-1")
        successor = authority.open(authority.issue(hs.admit_run(db, a_run("run-2"))))
        assert successor.checkpoint_load(CLAUDE_SESSION_KIND, KEY) == []

    def test_an_unrelated_conversations_run_sees_nothing_of_this_one(self, db, authority, session):
        session.checkpoint([entry("a")])
        seed_conversation(db, conversation_id="c2")
        other = authority.open(authority.issue(hs.admit_run(db, a_run("run-2", conversation_id="c2"))))
        assert other.checkpoint_load(CLAUDE_SESSION_KIND, KEY) == []
        assert other.checkpoint_load(JOURNAL_KIND) == []

    def test_a_staged_row_is_addressed_only_by_its_fence(self, db, session):
        session.checkpoint([entry("a")])
        with db.read() as view:
            assert cp.staged_count_in(view, "run-1", 1) == 1
            assert cp.staged_count_in(view, "run-1", 2) == 0, "another generation is another key"
            assert cp.staged_count_in(view, "run-2", 1) == 0

    def test_a_host_without_a_reader_refuses_the_read_operations(self, db, run):
        bare = SessionAuthority(db, secret=b"0" * 32, checkpoints=lambda scope, entries: 0, clock=lambda: NOW)
        session = bare.open(bare.issue(run))
        assert session.checkpoint([]) == 0
        with pytest.raises(UnsupportedOperation):
            session.checkpoint_load(CLAUDE_SESSION_KIND, KEY)
        with pytest.raises(UnsupportedOperation):
            session.checkpoint_subkeys(CLAUDE_SESSION_KIND, KEY)


# --- promotion by the commit -----------------------------------------------------------------------


class TestPromotion:
    def test_the_turn_and_its_checkpoints_land_in_one_transaction(self, db, authority, session):
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint([entry("a"), entry("b"), entry("s1", subpath="agents/x")])
        outcome = session.commit({"turn": 1})
        assert outcome.committed
        assert outcome.outcome["checkpoints"] == {"promoted": 3, "discarded": 0}
        assert [e["uuid"] for e in durable(db)] == ["a", "b"]
        assert [e["uuid"] for e in durable(db, subpath="agents/x")] == ["s1"]
        with db.read() as view:
            assert cp.staged_count_in(view, "run-1", 1) == 0, "a promoted fence is emptied"

    def test_promotion_preserves_interleaved_stream_order(self, db, authority, session):
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint(
            [entry("m1"), entry("s1", subpath="sub"), entry("m2"), entry("s2", subpath="sub"), entry("m3")]
        )
        session.commit({"turn": 1})
        assert [e["uuid"] for e in durable(db)] == ["m1", "m2", "m3"]
        assert [e["uuid"] for e in durable(db, subpath="sub")] == ["s1", "s2"]

    def test_promotion_appends_after_what_was_already_committed(self, db, authority, session):
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            append_session_entries_in(txn, "t1", "c1", KEY, [{"uuid": "old"}])
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint([entry("new")])
        session.commit({"turn": 1})
        assert [e["uuid"] for e in durable(db)] == ["old", "new"]

    def test_an_entry_already_committed_is_not_promoted_twice(self, db, authority, session):
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1")) as txn:
            append_session_entries_in(txn, "t1", "c1", KEY, [{"uuid": "a"}])
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint([entry("a"), entry("b")])
        session.commit({"turn": 1})
        assert [e["uuid"] for e in durable(db)] == ["a", "b"]

    def test_the_journal_kind_is_not_promoted_beside_the_commits_own_memory(self, db, authority, session):
        """The commit record carries the turn's final memory; promoting the staged chunks as well
        would append the same items twice."""
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint([{"kind": JOURNAL_KIND, "payload": chunk([{"role": "user"}])}])
        outcome = session.commit({"turn": 1})
        assert outcome.outcome["checkpoints"] == {"promoted": 0, "discarded": 1}
        with db.read() as view:
            assert len(view.prefix(MEMORY_JOURNAL, "t1", "c1")) == 1

    def test_a_refused_commit_promotes_nothing_and_leaves_the_fence_staged(self, db, authority, session):
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(refuse="policy"), authority.checkpoints)
        session.checkpoint([entry("a")])
        outcome = session.commit({"turn": 1})
        assert outcome.status == hs.COMMIT_REFUSED
        assert durable(db) == []
        with db.read() as view:
            assert cp.staged_count_in(view, "run-1", 1) == 1

    def test_a_failed_commit_promotes_nothing(self, db, authority, session):
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(explode=True), authority.checkpoints)
        session.checkpoint([entry("a")])
        assert session.commit({"turn": 1}).status == hs.COMMIT_FAILED
        assert durable(db) == []

    def test_a_retried_commit_promotes_once(self, db, authority, session):
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint([entry("a")])
        first = session.commit({"turn": 1})
        again = session.commit({"turn": 1})
        assert again.commit_id == first.commit_id and again.committed
        assert [e["uuid"] for e in durable(db)] == ["a"]

    def test_the_wrapper_delegates_prepare(self, authority, session):
        inner = Turn()
        pipeline = CheckpointCommitPipeline(inner, authority.checkpoints)
        assert pipeline.prepare(session.scope, {"turn": 1}) == {"turn": 1}

    def test_a_pipeline_without_prepare_is_wrapped_unchanged(self, authority, session):
        pipeline = CheckpointCommitPipeline(lambda txn, scope, prepared: {"ok": True}, authority.checkpoints)
        assert pipeline.prepare(session.scope, {"turn": 1}) == {"turn": 1}


# --- the ends of a run that never committed ----------------------------------------------------------


class TestCleanup:
    def test_the_shipped_policies_are_what_the_adr_declares(self):
        claude = DEFAULT_POLICIES[CLAUDE_SESSION_KIND]
        assert (claude.on_commit, claude.on_cancelled) == (PROMOTE, PROMOTE)
        assert (claude.on_failed, claude.on_abandoned) == (DISCARD, DISCARD)
        assert all(
            DEFAULT_POLICIES[JOURNAL_KIND].disposition(reason) == DISCARD
            for reason in (COMMITTED, CANCELLED, FAILED, ABANDONED)
        )

    def test_a_cancelled_run_keeps_the_claude_mirror_for_the_next_resume(self, db, checkpoints, session):
        session.checkpoint([entry("a"), {"kind": JOURNAL_KIND, "payload": chunk([{"role": "user"}])}])
        assert checkpoints.settle("run-1", reason=CANCELLED) == {"promoted": 1, "discarded": 1}
        assert [e["uuid"] for e in durable(db)] == ["a"]
        with db.read() as view:
            assert view.prefix(MEMORY_JOURNAL, "t1", "c1") == []

    def test_a_failed_commit_leaves_no_continuation_state_behind(self, db, checkpoints, session):
        session.checkpoint([entry("a")])
        assert checkpoints.settle("run-1", reason=FAILED) == {"promoted": 0, "discarded": 1}
        assert durable(db) == []

    def test_an_abandoned_run_leaves_no_continuation_state_behind(self, db, checkpoints, session):
        session.checkpoint([entry("a")])
        assert checkpoints.settle("run-1", reason=ABANDONED) == {"promoted": 0, "discarded": 1}
        assert durable(db) == []

    def test_settling_is_idempotent(self, checkpoints, session):
        session.checkpoint([entry("a")])
        checkpoints.settle("run-1", reason=CANCELLED)
        assert checkpoints.settle("run-1", reason=CANCELLED) == {"promoted": 0, "discarded": 0}

    def test_a_deployment_may_declare_another_policy(self, db, authority, run):
        keep = HostCheckpoints(
            db,
            journal=MemoryJournalStore(db),
            policies={JOURNAL_KIND: CheckpointPolicy(on_commit=PROMOTE, on_cancelled=PROMOTE)},
            clock=lambda: NOW,
        )
        host = SessionAuthority(db, secret=b"0" * 32, checkpoints=keep, clock=lambda: NOW)
        session = host.open(host.issue(run))
        session.checkpoint([{"kind": JOURNAL_KIND, "payload": chunk([{"role": "user"}])}])
        assert keep.settle("run-1", reason=CANCELLED) == {"promoted": 1, "discarded": 0}
        assert MemoryJournalStore(db).materialize("t1", "c1")[0] == fold_chunks([b'[{"role": "user"}]'])

    def test_the_sweep_leaves_a_running_turn_alone(self, checkpoints, session):
        session.checkpoint([entry("a")])
        assert checkpoints.sweep(older_than_seconds=0) == {"fences": 0, "promoted": 0, "discarded": 0}

    def test_the_sweep_settles_a_run_nobody_released(self, db, checkpoints, session):
        session.checkpoint([entry("a")])
        hs.revoke_capability(db, "run-1", hs.REVOKED_REPLACED)
        report = checkpoints.sweep(older_than_seconds=0)
        assert report == {"fences": 1, "promoted": 0, "discarded": 1}
        with db.read() as view:
            assert cp.fences_of_conversation_in(view, "t1", "c1") == []

    def test_a_fence_whose_run_record_is_gone_is_discarded(self, db, checkpoints, session):
        session.checkpoint([entry("a")])
        with db.write_sync(hs.HOST.module_id) as txn:
            txn.delete(hs.RUNS, ("run-1",))
        assert checkpoints.settle("run-1", reason=ABANDONED) == {"promoted": 0, "discarded": 1}
        assert durable(db) == []

    def test_released_reason_maps_a_commit_status_to_a_cleanup(self):
        assert released_reason(hs.COMMIT_COMMITTED) == COMMITTED
        assert released_reason(hs.COMMIT_REFUSED) == FAILED
        assert released_reason(hs.COMMIT_FAILED) == FAILED
        assert released_reason(hs.COMMIT_UNKNOWN) == CANCELLED

    def test_an_unknown_reason_is_a_programming_error(self):
        with pytest.raises(ValueError):
            DEFAULT_POLICIES[CLAUDE_SESSION_KIND].disposition("invented")


# --- erasure ------------------------------------------------------------------------------------


class TestErasure:
    def test_erasing_a_conversation_covers_its_staged_checkpoints(self, db, session):
        session.checkpoint([entry("a")])
        report = erase_conversation(db, "t1", "c1")
        assert report["staged_checkpoints"] == 1
        with db.read() as view:
            assert cp.fences_of_conversation_in(view, "t1", "c1") == []

    def test_erasing_a_conversation_revokes_its_live_runs(self, db, session):
        session.checkpoint([entry("a")])
        erase_conversation(db, "t1", "c1")
        with pytest.raises(CapabilityRevoked):
            session.checkpoint([entry("b")])

    def test_purging_the_memory_class_covers_staged_checkpoints(self, db, session):
        session.checkpoint([entry("a")])
        counts = purge_conversation_data(db, "t1", "c1", replay=False, memory=True)
        assert counts["staged_checkpoints"] == 1

    def test_purging_only_the_replay_class_leaves_them(self, db, session):
        session.checkpoint([entry("a")])
        counts = purge_conversation_data(db, "t1", "c1", replay=True, memory=False)
        assert counts["staged_checkpoints"] == 0
        with db.read() as view:
            assert cp.staged_count_in(view, "run-1", 1) == 1


# --- the SDK's own surface ----------------------------------------------------------------------


class TestSessionStores:
    """The two stores end at the same rows: that is what makes the host path a replacement rather
    than a second implementation."""

    def test_the_checkpoint_store_behaves_like_the_sdk_expects(self, db, authority, session):
        class Access:
            async def checkpoint(self, entries):
                return session.checkpoint(entries)

            async def checkpoint_load(self, kind, key):
                return session.checkpoint_load(kind, key)

            async def checkpoint_subkeys(self, kind, key):
                return session.checkpoint_subkeys(kind, key)

        store = CheckpointSessionStore(Access())

        async def exercise():
            assert await store.load(KEY) is None, "never written is not an empty transcript"
            await store.append(KEY, [{"uuid": "1"}, {"uuid": "2"}])
            await store.append({**KEY, "subpath": "sub/1"}, [{"uuid": "3"}])
            await store.append(KEY, [{"uuid": "2"}])
            assert [e["uuid"] for e in await store.load(KEY)] == ["1", "2"]
            assert await store.list_subkeys(KEY) == ["sub/1"]

        asyncio.run(exercise())

    def test_the_legacy_store_still_writes_the_same_rows(self, db):
        seed_conversation(db)
        store = RedbSessionStore(db, "t1", "c1")

        async def exercise():
            await store.append(KEY, [{"uuid": "1"}, {"uuid": "1"}, {"uuid": "2"}])
            assert [e["uuid"] for e in await store.load(KEY)] == ["1", "2"]

        asyncio.run(exercise())
        assert [e["uuid"] for e in durable(db)] == ["1", "2"]

    def test_a_promoted_fence_is_indistinguishable_from_a_legacy_append(self, db, authority, session):
        authority.commit_pipeline = CheckpointCommitPipeline(Turn(), authority.checkpoints)
        session.checkpoint([entry("1"), entry("2")])
        session.commit({"turn": 1})
        with db.read() as view:
            rows = view.prefix(CLAUDE_SESSIONS, "t1", "sess-1", "proj", "")
        assert [key[4] for key, _ in rows] == [0, 1]
        assert all(row["conversation_id"] == "c1" for _, row in rows)


# --- the storage layer on its own -----------------------------------------------------------------


class TestStagedRows:
    def test_seq_is_global_to_the_fence(self, db):
        rows = [
            cp.StagedEntry(kind="k", subkey="a", key={}, entry={"i": 0}),
            cp.StagedEntry(kind="k", subkey="b", key={}, entry={"i": 1}),
            cp.StagedEntry(kind="k", subkey="a", key={}, entry={"i": 2}),
        ]
        with db.write_sync(hs.HOST.module_id) as txn:
            cp.stage_in(txn, run_id="r", generation=0, tenant="t1", conversation_id="c1", entries=rows)
        with db.read() as view:
            assert [e.seq for e in cp.staged_in(view, "r", 0)] == [0, 1, 2]
            assert [e.entry["i"] for e in cp.staged_in(view, "r", 0, subkey="a")] == [0, 2]
            assert cp.staged_subkeys_in(view, "r", 0) == ["a", "b"]

    def test_a_second_batch_continues_the_numbering(self, db):
        def stage(i):
            with db.write_sync(hs.HOST.module_id) as txn:
                cp.stage_in(
                    txn,
                    run_id="r",
                    generation=0,
                    tenant="t1",
                    conversation_id="c1",
                    entries=[cp.StagedEntry(kind="k", subkey="a", key={}, entry={"i": i})],
                )

        stage(0)
        stage(1)
        with db.read() as view:
            assert [e.entry["i"] for e in cp.staged_in(view, "r", 0)] == [0, 1]

    def test_discarding_a_fence_takes_its_index_rows_with_it(self, db):
        with db.write_sync(hs.HOST.module_id) as txn:
            cp.stage_in(
                txn,
                run_id="r",
                generation=0,
                tenant="t1",
                conversation_id="c1",
                entries=[cp.StagedEntry(kind="k", subkey="a", key={}, entry={}, entry_uuid="u")],
            )
        with db.write_sync(hs.HOST.module_id) as txn:
            assert cp.discard_in(txn, "r", 0, tenant="t1", conversation_id="c1") == 1
        with db.read() as view:
            assert cp.staged_in(view, "r", 0) == []
            assert cp.fences_of_conversation_in(view, "t1", "c1") == []
            assert cp.all_fences_in(view) == []

    def test_a_fence_index_row_carries_the_time_it_was_first_staged(self, db):
        later = NOW + timedelta(minutes=5)
        with db.write_sync(hs.HOST.module_id) as txn:
            cp.stage_in(
                txn,
                run_id="r",
                generation=0,
                tenant="t1",
                conversation_id="c1",
                entries=[cp.StagedEntry(kind="k", subkey="a", key={}, entry={})],
                staged_at=later,
            )
        with db.read() as view:
            assert cp.all_fences_in(view) == [("t1", "c1", "r", 0, later)]

    def test_the_host_schema_declares_the_checkpoint_tables(self, db):
        inspection = hs.inspect_host_schema(db)
        assert inspection.present
        for name in ("checkpoints", "checkpoints_by_uuid", "checkpoints_by_conversation"):
            assert name in inspection.counts
