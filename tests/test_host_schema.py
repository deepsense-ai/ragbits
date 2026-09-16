"""The host schema (ADR 0127, T07): runs, commits, revocations, revisions and the canary salt on
every record backend — redb, SQLite and PostgreSQL through the shared ``storage_db`` fixture."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history.host_schema import (
    CAPABILITY_REVOCATIONS,
    COMMITS,
    CONVERSATION_REVISIONS,
    HOST,
    HOST_SCHEMA,
    RUNS,
    CommitMismatch,
    CommitRefused,
    RevisionAlreadyAssigned,
    RevisionTransitionRefused,
    RunAlreadyAdmitted,
    RunNotAdmitted,
    RunRecord,
    apply_host_schema,
    canary_key,
    choose_revision,
    commit_once,
    commit_status,
    derive_commit_id,
    inspect_host_schema,
    payload_digest,
)
from rb2.history.tables import CONVERSATIONS, CORE, CORE_SCHEMA, MESSAGES
from rb2.db import Context, Database, SqliteOptions, apply_schemas


@pytest.fixture
def db(storage_db: Database) -> Database:
    apply_schemas(
        storage_db,
        {"core": CORE_SCHEMA, HOST.module_id: HOST_SCHEMA},
        # The owners the serving boot stamps, so inspection reports the same owner it would.
        {"core": hs.HOST_OWNER, HOST.module_id: hs.HOST_OWNER},
    )
    return storage_db


def run(run_id: str = "run-1", **overrides) -> RunRecord:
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
        admitted_at=datetime.now(timezone.utc),
    )
    fields.update(overrides)
    return RunRecord(**fields)


def reopen(db: Database) -> Database:
    """The same store through a fresh handle — a host restart."""
    db.close()
    if db.path.parts[0] == "postgres":
        return Database.open_postgres(os.environ["RAGBITS_TEST_POSTGRES_DSN"], schema=db.path.name)
    if db.path.suffix == ".sqlite":
        return Database.open_sqlite(db.path)
    return Database.open(db.path)


def read_only(db: Database) -> Database | None:
    """An inspection handle that cannot write, where the backend offers one."""
    if db.path.parts[0] == "postgres":
        return Database.open_postgres(os.environ["RAGBITS_TEST_POSTGRES_DSN"], schema=db.path.name, read_only=True)
    if db.path.suffix == ".sqlite":
        return Database.open_sqlite(db.path, options=SqliteOptions(read_only=True))
    return None


def write_message(txn, tenant: str, conversation_id: str, seq: int, text: str) -> None:
    txn.put(MESSAGES, (tenant, conversation_id, seq), {"turn_index": 0, "native": {"text": text}})


def messages(db: Database, tenant: str = "t1", conversation_id: str = "c1") -> list[tuple]:
    with db.read() as view:
        return view.prefix(MESSAGES, tenant, conversation_id)


# --- schema application and inspection --------------------------------------------------------------


class TestSchema:
    def test_host_tables_are_created_additively_and_never_replicate(self, storage_db):
        actions = apply_schemas(storage_db, {"core": CORE_SCHEMA})
        assert actions == {"core": f"initialized at v{CORE_SCHEMA.version}"}
        core_replicating = storage_db.replicating
        assert core_replicating
        assert apply_host_schema(storage_db) == {"host": "initialized at v1"}
        assert apply_host_schema(storage_db) == {"host": "current (v1)"}
        # The published replicating set is the union, not the last schema applied.
        assert storage_db.replicating == core_replicating
        assert all(not spec.replicate for spec in HOST_SCHEMA.tables)
        assert CONVERSATIONS.full in storage_db.specs and RUNS.full in storage_db.specs

    def test_inspection_reports_a_missing_schema_without_creating_it(self, storage_db):
        apply_schemas(storage_db, {"core": CORE_SCHEMA})
        report = inspect_host_schema(storage_db)
        assert report.present is False and report.format_version is None
        with storage_db.read() as view:
            assert RUNS.full not in view.tables()

    def test_inspection_over_a_read_only_handle(self, db):
        hs.admit_run(db, run())
        hs.canary_salt(db)
        handle = read_only(db)
        if handle is None:
            pytest.skip("redb has no read-only inspection handle")
        try:
            report = inspect_host_schema(handle)
            assert report.present and report.format_version == 1 and report.owner == "ragbits"
            assert report.active_runs == 1 and report.salt_present
            assert report.counts["runs"] == 1
            with pytest.raises(PermissionError):
                hs.admit_run(handle, run("run-2"))
        finally:
            handle.close()

    def test_legacy_tables_are_untouched(self, db):
        with db.write_sync(CORE.module_id) as txn:
            txn.put(CONVERSATIONS, ("t1", "c1"), {"status": "active", "user_id": "alice"})
        hs.admit_run(db, run())
        commit_once(db, run_id="run-1", commit_id="k", digest="d", body=lambda txn: None)
        hs.release_run(db, "run-1")
        with db.read() as view:
            assert view.count(CONVERSATIONS) == 1
            assert view.get(CONVERSATIONS, ("t1", "c1")) == {"status": "active", "user_id": "alice"}


# --- runs and revocations --------------------------------------------------------------------------


class TestRuns:
    def test_admit_release_and_liveness(self, db):
        admitted = hs.admit_run(db, run())
        assert hs.get_run(db, "run-1") == admitted
        with pytest.raises(RunAlreadyAdmitted):
            hs.admit_run(db, run())
        with db.read() as view:
            assert hs.run_is_live_in(view, "run-1") == admitted
            assert [r.run_id for r in hs.runs_of_conversation_in(view, "t1", "c1")] == ["run-1"]
        released = hs.release_run(db, "run-1")
        assert released.status == "released" and released.released_at is not None
        assert hs.release_run(db, "run-1") == released  # idempotent
        with db.read() as view:
            with pytest.raises(RunNotAdmitted):
                hs.run_is_live_in(view, "run-1")
            assert hs.revocation_in(view, "run-1").reason == "released"
            assert hs.runs_of_conversation_in(view, "t1", "c1") == []
            assert len(hs.runs_of_conversation_in(view, "t1", "c1", active_only=False)) == 1

    def test_unknown_run_is_not_live(self, db):
        with db.read() as view:
            with pytest.raises(RunNotAdmitted):
                hs.run_is_live_in(view, "nope")
        with pytest.raises(RunNotAdmitted):
            hs.release_run(db, "nope")

    def test_first_revocation_reason_wins(self, db):
        hs.admit_run(db, run())
        first = hs.revoke_capability(db, "run-1", "operator")
        second = hs.revoke_capability(db, "run-1", "erased")
        assert first == second and second.reason == "operator"
        assert second.tenant == "t1" and second.conversation_id == "c1"
        with db.read() as view:
            with pytest.raises(RunNotAdmitted, match="revoked"):
                hs.run_is_live_in(view, "run-1")

    def test_erasure_revokes_every_active_run_of_the_conversation(self, db):
        hs.admit_run(db, run("a"))
        hs.admit_run(db, run("b", conversation_id="c2", scope="s2"))
        hs.admit_run(db, run("c", tenant="t2", scope="s3"))
        with db.write_sync(CORE.module_id) as txn:  # from inside a core-scoped erase transaction
            revoked = hs.revoke_conversation_in(txn, "t1", "c1")
        assert [r.run_id for r in revoked] == ["a"]
        with db.read() as view:
            assert hs.revocation_in(view, "a").reason == "erased"
            assert hs.revocation_in(view, "b") is None and hs.revocation_in(view, "c") is None

    def test_replaced_generation_loses_its_capability(self, db):
        hs.admit_run(db, run("old", generation=1))
        hs.admit_run(db, run("new", generation=2))
        hs.admit_run(db, run("other", scope="elsewhere", generation=1))
        with db.write_sync(HOST.module_id) as txn:
            revoked = hs.revoke_replaced_generations_in(txn, "travel--t1--c1", 2)
        assert [r.run_id for r in revoked] == ["old"]
        with db.read() as view:
            assert hs.revocation_in(view, "old").reason == "replaced_generation"
            hs.run_is_live_in(view, "new")
            hs.run_is_live_in(view, "other")


# --- commits ----------------------------------------------------------------------------------------


class TestCommits:
    def test_identical_commits_are_answered_from_the_record(self, db):
        hs.admit_run(db, run())
        record = {"events": [{"type": "TEXT_MESSAGE_CONTENT", "delta": "hi"}], "usage": {"input_tokens": 3}}
        digest = payload_digest(record)
        commit_id = derive_commit_id("run-1", digest)
        calls = []

        def body(txn):
            calls.append(1)
            write_message(txn, "t1", "c1", 0, "hi")
            return {"turn_index": 0}

        first = commit_once(db, run_id="run-1", commit_id=commit_id, digest=digest, body=body, module_id=CORE.module_id)
        assert first.committed and first.outcome == {"turn_index": 0}
        assert first.tenant == "t1" and first.conversation_id == "c1"
        # The acknowledgement was lost; the runtime asks, then retries the very same commit.
        assert commit_status(db, "run-1", commit_id) == first
        second = commit_once(
            db, run_id="run-1", commit_id=commit_id, digest=digest, body=body, module_id=CORE.module_id
        )
        assert second == first and calls == [1]
        assert len(messages(db)) == 1

    def test_mismatched_reuse_of_a_commit_id_is_rejected(self, db):
        hs.admit_run(db, run())
        commit_once(db, run_id="run-1", commit_id="k", digest="a", body=lambda txn: None)
        with pytest.raises(CommitMismatch):
            commit_once(db, run_id="run-1", commit_id="k", digest="b", body=lambda txn: None)
        with db.write_sync(HOST.module_id) as txn:
            with pytest.raises(CommitMismatch):
                hs.record_commit_in(txn, "run-1", "k", "b", "failed")

    def test_unknown_or_released_run_cannot_commit(self, db):
        with pytest.raises(RunNotAdmitted):
            commit_once(db, run_id="ghost", commit_id="k", digest="d", body=lambda txn: None)
        hs.admit_run(db, run())
        hs.release_run(db, "run-1")
        with pytest.raises(RunNotAdmitted):
            commit_once(db, run_id="run-1", commit_id="k", digest="d", body=lambda txn: None)
        assert commit_status(db, "run-1", "k") is None  # unknown: nothing was decided

    def test_refusal_rolls_the_turn_back_and_records_refused(self, db):
        hs.admit_run(db, run())

        def body(txn):
            write_message(txn, "t1", "c1", 0, "secret")
            raise CommitRefused("policy", rule="no-secrets")

        outcome = commit_once(db, run_id="run-1", commit_id="k", digest="d", body=body, module_id=CORE.module_id)
        assert outcome.status == "refused" and outcome.outcome == {"reason": "policy", "rule": "no-secrets"}
        assert messages(db) == []
        assert commit_status(db, "run-1", "k").status == "refused"
        # A refusal is final for that binding; the same id cannot later be committed.
        again = commit_once(
            db, run_id="run-1", commit_id="k", digest="d", body=lambda txn: None, module_id=CORE.module_id
        )
        assert again.status == "refused"

    def test_store_failure_records_failed_and_leaves_no_rows(self, db):
        hs.admit_run(db, run())

        def body(txn):
            write_message(txn, "t1", "c1", 0, "partial")
            raise OSError("disk full")

        outcome = commit_once(db, run_id="run-1", commit_id="k", digest="d", body=body, module_id=CORE.module_id)
        assert outcome.status == "failed" and outcome.outcome["error"] == "OSError: disk full"
        assert messages(db) == []
        assert commit_status(db, "run-1", "k").status == "failed"

    def test_outcome_survives_a_restart(self, db):
        hs.admit_run(db, run())
        commit_once(db, run_id="run-1", commit_id="k", digest="d", body=lambda txn: {"n": 1})
        hs.release_run(db, "run-1")
        fresh = reopen(db)
        try:
            record = commit_status(fresh, "run-1", "k")
            assert record.committed and record.outcome == {"n": 1}
            with fresh.read() as view:
                assert hs.run_in(view, "run-1").status == "released"
                assert hs.revocation_in(view, "run-1").reason == "released"
        finally:
            fresh.close()

    def test_begin_commit_in_inside_the_turn_transaction(self, db):
        hs.admit_run(db, run())
        with db.write_sync(CORE.module_id, replicate=Context("t1", "c1", kind="turn")) as txn:
            assert hs.begin_commit_in(txn, "run-1", "k", "d") is None
            write_message(txn, "t1", "c1", 0, "hi")
            hs.record_commit_in(txn, "run-1", "k", "d", "committed", {"turn_index": 0})
        with db.read() as view:
            assert view.count(COMMITS) == 1
            assert hs.begin_commit_in(view, "run-1", "k", "d").committed  # type: ignore[arg-type]

    def test_a_lost_claim_leaves_the_status_unknown(self, db):
        from rb2.db import ConversationClaimLost

        hs.admit_run(db, run())
        claim = db.try_claim_conversation("t1", "c1")
        assert claim is not None
        claim.close()
        with db.claim_scope(claim):
            with pytest.raises(ConversationClaimLost):
                commit_once(db, run_id="run-1", commit_id="k", digest="d", body=lambda txn: None)
        assert commit_status(db, "run-1", "k") is None

    def test_digest_is_canonical(self):
        assert payload_digest({"b": 1, "a": [1, 2]}) == payload_digest({"a": [1, 2], "b": 1})
        assert payload_digest({"a": 1}) != payload_digest({"a": 2})
        assert payload_digest(b"raw") == payload_digest(bytearray(b"raw"))
        assert derive_commit_id("r", "d") == derive_commit_id("r", "d") != derive_commit_id("r2", "d")
        assert len(derive_commit_id("r", "d")) == 32

    def test_status_vocabulary(self, db):
        with db.write_sync(HOST.module_id) as txn:
            with pytest.raises(ValueError):
                hs.record_commit_in(txn, "r", "k", "d", "unknown")


# --- revision assignment and the canary key --------------------------------------------------------------


class TestRevisions:
    def test_salt_is_generated_once_and_persists(self, db):
        salt = hs.canary_salt(db)
        assert len(salt) == 32 and hs.canary_salt(db) == salt
        fresh = reopen(db)
        try:
            assert hs.canary_salt(fresh) == salt
        finally:
            fresh.close()

    def test_key_is_domain_separated_and_length_prefixed(self):
        salt = b"s" * 32
        principal, kind = canary_key(salt, project="p", tenant="t", principal="u")
        assert kind == "principal"
        assert canary_key(salt, project="p", tenant="t", principal="u")[0] == principal
        assert canary_key(b"x" * 32, project="p", tenant="t", principal="u")[0] != principal
        # A conversation id equal to the principal's bytes lands in another bucket family.
        conversation, kind = canary_key(salt, project="p", conversation_id="u")
        assert kind == "conversation" and conversation != principal
        # Length prefixes: ("ab", "c") and ("a", "bc") are different keys.
        assert (
            canary_key(salt, project="p", tenant="ab", principal="c")[0]
            != canary_key(salt, project="p", tenant="a", principal="bc")[0]
        )
        with pytest.raises(ValueError):
            canary_key(salt, project="p", principal="u")
        with pytest.raises(ValueError):
            canary_key(salt, project="p")

    def test_choose_revision_walks_declared_order(self):
        assert choose_revision(0, [("blue", 1)]) == "blue"
        assert choose_revision(7, [("blue", 0), ("green", 1)]) == "green"
        weights = [("blue", 3), ("green", 1)]
        assert [choose_revision(k, weights) for k in range(8)] == ["blue"] * 3 + ["green"] + ["blue"] * 3 + ["green"]
        with pytest.raises(ValueError):
            choose_revision(1, [("blue", 0)])
        with pytest.raises(ValueError):
            choose_revision(1, [])

    def test_assignment_is_written_once_and_never_rebucketed(self, db):
        with db.write_sync(HOST.module_id) as txn:
            first = hs.assign_revision_in(txn, "t1", "c1", "blue", project="p", key_kind="conversation")
            assert hs.assign_revision_in(txn, "t1", "c1", "blue", project="p", key_kind="principal") == first
            with pytest.raises(RevisionAlreadyAssigned):
                hs.assign_revision_in(txn, "t1", "c1", "green", project="p", key_kind="principal")
        assert hs.assigned_revision(db, "t1", "c1") == "blue"
        assert hs.assigned_revision(db, "t1", "other") is None
        with db.read() as view:
            assert hs.conversations_on_revision_in(view, "t1", "blue") == ["c1"]
            assert view.count(CONVERSATION_REVISIONS) == 1

    def test_transition_is_explicit_and_checked(self, db):
        with db.write_sync(HOST.module_id) as txn:
            hs.assign_revision_in(txn, "t1", "c1", "blue", project="p", key_kind="conversation")
            with pytest.raises(RevisionTransitionRefused):
                hs.transition_revision_in(txn, "t1", "c1", from_revision="green", to_revision="red")
            with pytest.raises(RevisionTransitionRefused):
                hs.transition_revision_in(txn, "t1", "missing", from_revision="blue", to_revision="red")
            moved = hs.transition_revision_in(txn, "t1", "c1", from_revision="blue", to_revision="green")
        assert moved.assigned_revision == "green" and moved.transitions[0]["from"] == "blue"
        assert hs.assigned_revision(db, "t1", "c1") == "green"
        with db.read() as view:
            assert hs.conversations_on_revision_in(view, "t1", "blue") == []
            assert hs.assigned_revision_in(view, "t1", "c1").transitions[0]["to"] == "green"


def test_revocations_table_is_keyed_by_run(db):
    hs.admit_run(db, run())
    hs.revoke_capability(db, "run-1", "operator")
    with db.read() as view:
        assert view.count(CAPABILITY_REVOCATIONS) == 1
