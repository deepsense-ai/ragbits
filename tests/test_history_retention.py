"""Retention tests: consumer-set TTLs, class-scoped purges, billing untouched.

Runs on the shared embedded-database ``db_conn`` fixture, synthetic rows only. Conversations are
aged by backdating ``updated_at`` on the registry row (moving its ``conversations_by_updated``
index entry with it) — the policy is activity-based, never creation-based.
"""

from __future__ import annotations

from datetime import timedelta

from rb2.core.session_store import RedbSessionStore
from rb2.core.store import AguiStore
from rb2.history.memory_journal import MemoryJournalStore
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
