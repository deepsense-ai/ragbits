"""Retention tests: consumer-set TTLs, class-scoped purges, journal pruning, billing untouched.

Runs on the shared embedded-database ``db_conn`` fixture, synthetic rows only. Conversations are
aged by backdating ``updated_at`` on the registry row (moving its ``conversations_by_updated``
index entry with it) — the policy is activity-based, never creation-based.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from rb2.core.session_store import RedbSessionStore
from rb2.core.store import AguiStore
from rb2.history.memory_journal import MemoryJournalStore, prune_superseded
from rb2.history.replication import install
from rb2.history.retention import (
    REMOVAL_RETENTION,
    RetentionPolicy,
    evict_conversation,
    purge,
    purge_conversation_data,
)
from rb2.history.tables import (
    AGUI_EVENTS,
    CLAUDE_SESSIONS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    MEMORY_JOURNAL,
    REPLICATION_OUTBOX,
    TURNS,
    now_utc,
    to_us,
)
from rb2.bugreports import BugReportStore
from rb2.feedback.store import FEEDBACK


def _seed_conversation(db_conn, tenant: str, cid: str, *, session_id: str | None = None) -> None:
    """One served turn's worth of data: events + usage + journal memory (+ Claude session mirror)."""
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, cid) as txn:
        store.append_events(tenant, cid, 0, "r-0", [{"type": "RUN_STARTED"}, {"type": "RUN_FINISHED"}])
        store.append_usage(
            tenant, cid, 0, "openai", "m", {"input_tokens": 1, "output_tokens": 1}, actor_user_id="google_bob"
        )
        MemoryJournalStore(db_conn).append_entry(tenant, cid, f'[{{"memory of": "{cid}"}}]'.encode(), txn=txn)
    store.set_title_if_empty(tenant, cid, "what does employee X earn?")
    if session_id:
        store.set_provider_session_id(tenant, cid, session_id)
        with db_conn.write_sync(CORE.module_id) as txn:
            RedbSessionStore(db_conn, tenant)._append_in(
                txn, {"project_key": "proj", "session_id": session_id}, [{"uuid": "e1", "type": "user"}]
            )


def _age(db_conn, tenant: str, cid: str, days: int) -> None:
    """Backdate last activity, keeping the by-updated index consistent with the row."""
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, cid))
        txn.delete(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), cid))
        row["updated_at"] = now_utc() - timedelta(days=days)
        txn.put(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), cid), {})
        txn.put(CONVERSATIONS, (tenant, cid), row)


def _row(db_conn, tenant: str, cid: str) -> dict:
    """The stored conversation row, not the projection ``AguiStore.get_conversation`` serves: the
    removal marker is replicated state the launcher reads, and the product API does not carry it."""
    with db_conn.read() as view:
        return view.get(CONVERSATIONS, (tenant, cid))


def _counts(db_conn, tenant: str, cid: str) -> dict:
    with db_conn.read() as view:
        return {
            "events": len(view.prefix(AGUI_EVENTS, tenant, cid)),
            "turns": len(view.prefix(TURNS, tenant, cid)),
            "sessions": len(view.prefix(CLAUDE_SESSIONS, tenant)),
            "journal": len(view.prefix(MEMORY_JOURNAL, tenant, cid)),
            "conv": int(view.get(CONVERSATIONS, (tenant, cid)) is not None),
        }


def test_purge_classes_are_independent_and_usage_survives(db_conn, tenant):
    _seed_conversation(db_conn, tenant, "c1", session_id="s1")

    purge_conversation_data(db_conn, tenant, "c1", replay=True)
    after_replay = _counts(db_conn, tenant, "c1")
    assert after_replay["events"] == 0  # replay gone
    assert after_replay["journal"] == 1 and after_replay["sessions"] == 1  # memory intact
    # the title is derived from the opening message — content must not outlive the replay purge
    assert AguiStore(db_conn).get_conversation(tenant, "c1")["title"] is None

    counts = purge_conversation_data(db_conn, tenant, "c1", memory=True)
    assert counts["memory_journal"] == 1
    after_memory = _counts(db_conn, tenant, "c1")
    assert after_memory["journal"] == 0 and after_memory["sessions"] == 0
    assert MemoryJournalStore(db_conn).materialize(tenant, "c1") is None  # non-resumable now
    assert AguiStore(db_conn).get_provider_session_id(tenant, "c1") is None

    # billing/audit and the registry row are never retention's to take
    assert after_memory["turns"] == 1
    assert after_memory["conv"] == 1

    # Deliberate asymmetry with erasure: a purge ages *content*, and the conversation
    # row and its owner both survive it, so keeping the turn's writer exposes nothing new. Only an
    # outright erase scrubs the attribution.
    with db_conn.read() as view:
        [(_, turn_row)] = view.prefix(TURNS, tenant, "c1")
    assert turn_row["actor_user_id"] == "google_bob"


def test_purge_records_that_it_took_the_replay(db_conn, tenant):
    """A purged conversation and one nobody spoke in leave the same empty event range; only the
    row can tell a reader which it is looking at (ADR 0061). Written when the replay class goes,
    with the reason, and never on the memory-only purge — the transcript is untouched by that."""
    _seed_conversation(db_conn, tenant, "c1")

    purge_conversation_data(db_conn, tenant, "c1", memory=True)
    assert _row(db_conn, tenant, "c1").get("replay_removed_at") is None

    before = now_utc()
    purge_conversation_data(db_conn, tenant, "c1", replay=True)
    row = _row(db_conn, tenant, "c1")
    assert row["replay_removal_reason"] == REMOVAL_RETENTION
    assert before <= row["replay_removed_at"] <= now_utc()
    # The marker is content *about* the conversation, not activity on it: a swept conversation must
    # not climb back up a sidebar ordered by last activity.
    assert row["updated_at"] < before


def test_eviction_leaves_no_removal_marker(db_conn, tenant):
    """Eviction drops the local rows while the aggregate keeps them (ADR 0027), so nothing was
    removed in the sense a reader cares about. Marking it would make the launcher's own copy
    report itself as purged."""
    _seed_conversation(db_conn, tenant, "c1")

    evict_conversation(db_conn, tenant, "c1")

    assert _row(db_conn, tenant, "c1").get("replay_removed_at") is None
    with db_conn.read() as view:
        assert len(view.prefix(AGUI_EVENTS, tenant, "c1")) == 0


def test_purge_never_reaches_extension_tables(db_conn, tenant):
    """Extensions own their conversation data now: retention's TTL purge no longer probes their
    tables (the old ``to_regclass`` sniffing — and with it the rating/comment split — is gone).
    A replay purge leaves feedback and bug reports fully intact; only *erasure* reaches them,
    through each extension's ``on_erase`` hook (covered in test_history_erasure)."""
    _seed_conversation(db_conn, tenant, "c-fb")
    FeedbackStore(db_conn).upsert_feedback(
        tenant,
        "c-fb",
        "m1",
        user_id="u1",
        rating="down",
        category="incorrect",
        comment="it made this up",
        apply_detail=True,
        allow_null_owner=True,  # _seed_conversation makes an ownerless (None) conversation
    )
    report_id = BugReportStore(db_conn).insert_bug_report(
        tenant,
        user_id="u1",
        kind="bug",
        description="see above",
        conversation_id="c-fb",
        include_conversation=True,
        allow_null_owner=True,
    )
    assert report_id is not None

    counts = purge_conversation_data(db_conn, tenant, "c-fb", replay=True, memory=True)
    assert "feedback_comments" not in counts  # the purge report speaks only for core tables

    assert FeedbackStore(db_conn).load_feedback(tenant, "c-fb") == [
        {"message_id": "m1", "rating": "down", "category": "incorrect", "comment": "it made this up"}
    ]
    from rb2.bugreports.store import REPORTS

    with db_conn.read() as view:
        report = view.get(REPORTS, (tenant, report_id))
    assert report is not None and report["conversation_id"] == "c-fb"


def test_purge_applies_ttls_from_last_activity(db_conn, tenant):
    _seed_conversation(db_conn, tenant, "old", session_id="s-old")
    _seed_conversation(db_conn, tenant, "idle")
    _seed_conversation(db_conn, tenant, "fresh")
    _age(db_conn, tenant, "old", days=100)
    _age(db_conn, tenant, "idle", days=40)

    policy = RetentionPolicy(replay_ttl_days=90, memory_idle_days=30)
    report = purge(db_conn, policy, tenant_id=tenant)

    assert report["replay_conversations"] == 1  # only 'old' crossed 90d
    assert report["memory_conversations"] == 2  # 'old' and 'idle' crossed 30d
    assert report["memory_journal"] == 2  # one journal row per purged conversation
    assert _counts(db_conn, tenant, "old")["events"] == 0
    assert MemoryJournalStore(db_conn).materialize(tenant, "idle") is None
    fresh = _counts(db_conn, tenant, "fresh")
    assert fresh["events"] == 2 and fresh["journal"] == 1  # untouched


def test_purge_dry_run_deletes_nothing(db_conn, tenant):
    _seed_conversation(db_conn, tenant, "old", session_id="s1")
    _age(db_conn, tenant, "old", days=100)

    report = purge(db_conn, RetentionPolicy(replay_ttl_days=30, memory_idle_days=30), tenant_id=tenant, dry_run=True)

    assert report["replay_conversations"] == 1
    assert report["memory_conversations"] == 1
    counts = _counts(db_conn, tenant, "old")
    assert counts["events"] == 2 and counts["journal"] == 1 and counts["sessions"] == 1


def test_purge_is_tenant_scoped(db_conn, tenant, tenant2):
    _seed_conversation(db_conn, tenant, "old")
    _seed_conversation(db_conn, tenant2, "old")
    _age(db_conn, tenant, "old", days=100)
    _age(db_conn, tenant2, "old", days=100)

    purge(db_conn, RetentionPolicy(replay_ttl_days=30), tenant_id=tenant)

    assert _counts(db_conn, tenant, "old")["events"] == 0
    assert _counts(db_conn, tenant2, "old")["events"] == 2  # untouched


# --- journal pruning (ADR 0109) ---------------------------------------------------------------


def _seed_journal(db_conn, tenant: str, cid: str, pattern: str) -> list[dict]:
    """Append rows shaped like ``pattern`` ('e' entry, 'c' checkpoint) on top of whatever the
    conversation's journal already holds, and return the memory it now materializes to.

    A checkpoint carries the whole state so far and an entry only its own item — the real write
    shapes, so ``materialize`` over the result is the real read."""
    journal = MemoryJournalStore(db_conn)
    materialized = journal.materialize(tenant, cid)
    state: list[dict] = json.loads(materialized[0]) if materialized else []
    for i, kind in enumerate(pattern):
        state.append({"turn": f"{cid}-{i}"})
        if kind == "c":
            journal.append_checkpoint(tenant, cid, json.dumps(state).encode())
        else:
            journal.append_entry(tenant, cid, json.dumps(state[-1:]).encode())
    return state


def _journal_kinds(db_conn, tenant: str, cid: str) -> list[tuple[int, str]]:
    with db_conn.read() as view:
        return [(key[2], row["kind"]) for key, row in view.prefix(MEMORY_JOURNAL, tenant, cid)]


def test_prune_leaves_the_head_read_byte_identical(db_conn, tenant):
    """The whole point: the rows behind the newest checkpoint are dead for materialization, so
    dropping them must not move a single byte of what a resuming agent loads."""
    cid = "prune-identical"
    state = _seed_journal(db_conn, tenant, cid, "eeceee")
    before = MemoryJournalStore(db_conn).materialize(tenant, cid)
    assert json.loads(before[0]) == state

    with db_conn.write_sync(CORE.module_id) as txn:
        pruned = prune_superseded(txn, tenant, cid, keep_checkpoints=1)

    assert pruned == 2  # the two entries before the checkpoint at seq 2
    assert _journal_kinds(db_conn, tenant, cid) == [(2, "checkpoint"), (3, "entry"), (4, "entry"), (5, "entry")]
    assert MemoryJournalStore(db_conn).materialize(tenant, cid) == before


def test_prune_keeps_k_checkpoints_and_shortens_rewind_permanently(db_conn, tenant):
    """K is the dial on rewind depth, and this is the trade-off stated as a test: a state that
    ``up_to_seq`` could reproduce before the prune is gone after it, for good."""
    cid = "prune-rewind"
    _seed_journal(db_conn, tenant, cid, "ecececec")  # checkpoints at seq 1, 3, 5, 7
    journal = MemoryJournalStore(db_conn)
    rewound = journal.materialize(tenant, cid, up_to_seq=2)
    assert rewound is not None and len(json.loads(rewound[0])) == 3

    with db_conn.write_sync(CORE.module_id) as txn:
        pruned = prune_superseded(txn, tenant, cid, keep_checkpoints=3)

    assert pruned == 3  # seq 0, 1, 2 — everything before the third-newest checkpoint at seq 3
    assert [seq for seq, _ in _journal_kinds(db_conn, tenant, cid)] == [3, 4, 5, 6, 7]
    assert journal.materialize(tenant, cid, up_to_seq=2) is None  # the time machine is shorter now
    assert len(json.loads(journal.materialize(tenant, cid)[0])) == 8  # the head read is untouched


def test_prune_does_nothing_without_enough_checkpoints(db_conn, tenant):
    """A journal of pure entries has no superseded rows — every one of them is folded by the head
    read — and neither has one with fewer checkpoints than K."""
    cid = "prune-entries-only"
    _seed_journal(db_conn, tenant, cid, "eeee")
    with db_conn.write_sync(CORE.module_id) as txn:
        assert prune_superseded(txn, tenant, cid, keep_checkpoints=1) == 0

    cid = "prune-too-few"
    _seed_journal(db_conn, tenant, cid, "ecee")
    with db_conn.write_sync(CORE.module_id) as txn:
        assert prune_superseded(txn, tenant, cid, keep_checkpoints=2) == 0
    assert len(_journal_kinds(db_conn, tenant, cid)) == 4

    # A checkpoint that is already the first row has nothing behind it either.
    cid = "prune-leading-checkpoint"
    _seed_journal(db_conn, tenant, cid, "cee")
    with db_conn.write_sync(CORE.module_id) as txn:
        assert prune_superseded(txn, tenant, cid, keep_checkpoints=1) == 0


def test_prune_rejects_a_keep_below_one(db_conn, tenant):
    """Keeping zero checkpoints would delete the rows the head read folds — not a retention
    policy, a corruption."""
    cid = "prune-zero"
    _seed_journal(db_conn, tenant, cid, "ece")
    with db_conn.write_sync(CORE.module_id) as txn, pytest.raises(ValueError, match="at least 1"):
        prune_superseded(txn, tenant, cid, keep_checkpoints=0)


def test_prune_finds_the_checkpoint_beyond_the_first_reverse_window(db_conn, tenant):
    """The tail is read in a doubling window, not scanned whole — a journal deeper than the first
    window must still find its checkpoint, and must not lose a row to the paging."""
    cid = "prune-deep"
    _seed_journal(db_conn, tenant, cid, "c" + "e" * 80)  # checkpoint at 0, far from the tail
    before = MemoryJournalStore(db_conn).materialize(tenant, cid)
    with db_conn.write_sync(CORE.module_id) as txn:
        assert prune_superseded(txn, tenant, cid, keep_checkpoints=1) == 0  # nothing behind seq 0

    _seed_journal(db_conn, tenant, cid, "e" * 40 + "c" + "e" * 5)  # a second checkpoint at seq 121
    with db_conn.write_sync(CORE.module_id) as txn:
        assert prune_superseded(txn, tenant, cid, keep_checkpoints=1) == 121

    assert [seq for seq, _ in _journal_kinds(db_conn, tenant, cid)] == list(range(121, 127))
    assert json.loads(MemoryJournalStore(db_conn).materialize(tenant, cid)[0])[:81] == json.loads(before[0])


def test_prune_leaves_seq_numbering_alone(db_conn, tenant):
    """``_append`` allocates from the head, and a prune only ever deletes behind a checkpoint —
    so the next turn continues the sequence rather than colliding with a pruned seq."""
    cid = "prune-numbering"
    state = _seed_journal(db_conn, tenant, cid, "eeceee")
    with db_conn.write_sync(CORE.module_id) as txn:
        prune_superseded(txn, tenant, cid, keep_checkpoints=1)

    journal = MemoryJournalStore(db_conn)
    state.append({"turn": "after-prune"})
    assert journal.append_entry(tenant, cid, json.dumps(state[-1:]).encode()) == 6
    assert journal.head_seq(tenant, cid) == 6
    assert json.loads(journal.materialize(tenant, cid)[0]) == state


def test_purge_prunes_the_journal_of_idle_conversations(db_conn, tenant):
    """Through the policy: an idle conversation loses its superseded rows, a fresh one keeps
    everything, and the conversation stays resumable either way."""
    _seed_conversation(db_conn, tenant, "j-idle")
    _seed_conversation(db_conn, tenant, "j-fresh")
    idle_state = _seed_journal(db_conn, tenant, "j-idle", "eecee")
    _seed_journal(db_conn, tenant, "j-fresh", "eecee")
    _age(db_conn, tenant, "j-idle", days=40)

    policy = RetentionPolicy(journal_idle_days=30)
    report = purge(db_conn, policy, tenant_id=tenant)

    assert report["journal_conversations"] == 1
    assert report["memory_conversations"] == 0
    assert report["memory_journal_pruned"] == 3  # the seeded row plus the two entries before it
    assert report["memory_journal"] == 0  # the class itself was never due
    journal = MemoryJournalStore(db_conn)
    assert json.loads(journal.materialize(tenant, "j-idle")[0]) == idle_state  # still resumable
    assert len(_journal_kinds(db_conn, tenant, "j-idle")) == 3
    assert len(_journal_kinds(db_conn, tenant, "j-fresh")) == 6  # untouched
    # A prune is not a replay purge: it leaves no removal marker and no clue on the row.
    assert _row(db_conn, tenant, "j-idle").get("replay_removed_at") is None


def test_purge_dry_run_prunes_nothing(db_conn, tenant):
    _seed_conversation(db_conn, tenant, "j-dry")
    _seed_journal(db_conn, tenant, "j-dry", "eecee")
    _age(db_conn, tenant, "j-dry", days=40)

    report = purge(db_conn, RetentionPolicy(journal_idle_days=30), tenant_id=tenant, dry_run=True)

    assert report["journal_conversations"] == 1
    assert report["memory_journal_pruned"] == 0
    assert len(_journal_kinds(db_conn, tenant, "j-dry")) == 6


def test_purge_takes_the_whole_journal_when_the_memory_class_is_due_too(db_conn, tenant):
    """Both knobs on one conversation: the class wins, in one transaction, the prune does not also
    count the rows the class delete already took — and the report does not claim a prune ran."""
    _seed_conversation(db_conn, tenant, "j-both")
    _seed_journal(db_conn, tenant, "j-both", "eecee")
    _age(db_conn, tenant, "j-both", days=100)

    report = purge(db_conn, RetentionPolicy(memory_idle_days=90, journal_idle_days=30), tenant_id=tenant)

    assert report["memory_journal"] == 6
    assert report["memory_journal_pruned"] == 0
    assert _journal_kinds(db_conn, tenant, "j-both") == []
    # The journal TTL matched it too, but the class delete pre-empted the prune: counting it as a
    # pruned conversation would read as "the prune ran and found nothing".
    assert report["memory_conversations"] == 1
    assert report["journal_conversations"] == 0


def test_prune_deletes_reach_the_replication_outbox(db_conn, tenant):
    """A prune is an ordinary replicating write (ADR 0033) — every row it removes is named on the
    envelope, or the aggregate keeps a copy this instance deliberately dropped."""
    _seed_conversation(db_conn, tenant, "j-repl")
    _seed_journal(db_conn, tenant, "j-repl", "eecee")
    _age(db_conn, tenant, "j-repl", days=40)

    previous = db_conn.outbox_writer
    install(db_conn)
    try:
        purge(db_conn, RetentionPolicy(journal_idle_days=30), tenant_id=tenant)
        with db_conn.read() as view:
            envelopes = [(key[0], row) for key, row in view.prefix(REPLICATION_OUTBOX) if row["tenant"] == tenant]
    finally:
        db_conn.outbox_writer = previous
        with db_conn.write_sync() as txn:
            for outbox_id, _ in envelopes:
                txn.delete(REPLICATION_OUTBOX, (outbox_id,))

    deleted = [row for _, envelope in envelopes for row in envelope["rows"] if row["table"] == MEMORY_JOURNAL.full]
    assert len(deleted) == 3
    assert all(row["value"] is None for row in deleted)  # a delete, not a rewrite
    assert [row["key"][2] for row in deleted] == [0, 1, 2]
