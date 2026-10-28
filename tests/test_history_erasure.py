"""Erasure tests: the deliberate "delete this conversation" — everything retention spares goes too.

Runs on the shared embedded-database ``db_conn`` fixture, synthetic rows only (no SDK, no
network). Extension-owned conversation data (feedback ratings, bug reports) is erased through
each extension's ``on_erase`` hook, passed as ``extension_erasers`` exactly the way the serve
app wires it.
"""

from __future__ import annotations

import pytest
from ag_ui.core import RunAgentInput
from rb2.core.adapter import TurnContext
from rb2.core.runtime import _persist_turn
from rb2.core.session_store import RedbSessionStore
from rb2.core.store import AguiStore
from rb2.history import retention
from rb2.history.blobs import RecordBlobStore
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.retention import (
    MAX_ERASE_DEPENDENTS,
    DependentConversation,
    ErasureRefused,
    dependents_fingerprint,
    erase_conversation,
)
from rb2.history.stores import OpenAIAgentsStore
from rb2.history.stores.base import ConversationErasedError
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOBS,
    CLAUDE_SESSIONS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CORE,
    LLM_CALLS,
    MEMORY_JOURNAL,
    REPLICATION_OUTBOX,
    TURNS,
)
from rb2.bugreports import BugReportStore
from rb2.bugreports import erase_conversation as bugreports_eraser
from rb2.bugreports.store import REPORTS
from rb2.db import Database, WriteView
from rb2.feedback.store import FEEDBACK
from rb2.feedback import erase_conversation as feedback_eraser
from rb2.serve.app import build_fastapi_app

#: What the serve app passes for the installed extensions (see build_fastapi_app's erase wiring).
EXTENSION_ERASERS = {"feedback": feedback_eraser, "bugreports": bugreports_eraser}


def _append_session(db_conn, tenant: str, key: dict, entries: list[dict], conversation_id: str | None = None) -> None:
    with db_conn.write_sync(CORE.module_id) as txn:
        RedbSessionStore(db_conn, tenant, conversation_id)._append_in(txn, key, entries)


def _seed(db_conn, tenant: str, cid: str, *, session_id: str | None = None, owner: str = "user-1") -> None:
    """A full conversation: events, usage, llm_calls, journal memory, annotations, title, user."""
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, cid, owner_user_id=owner) as txn:
        store.append_events(tenant, cid, 0, "r-0", [{"type": "RUN_STARTED"}, {"type": "RUN_FINISHED"}])
        store.append_usage(tenant, cid, 0, "openai", "m", {"input_tokens": 10, "output_tokens": 5})
        store.append_llm_calls(tenant, cid, 0, [{"provider": "openai", "model": "m", "input_tokens": 10}])
        MemoryJournalStore(db_conn).append_entry(tenant, cid, f'[{{"memory of": "{cid}"}}]'.encode(), txn=txn)
        store.set_title_if_empty(tenant, cid, "what is the salary of X?")
    if session_id:
        store.set_provider_session_id(tenant, cid, session_id)
        _append_session(
            db_conn, tenant, {"project_key": "proj", "session_id": session_id}, [{"uuid": "e1", "type": "user"}]
        )
    with db_conn.write_sync(CORE.module_id) as txn:  # annotations live in the registry row's metadata
        row = txn.get(CONVERSATIONS, (tenant, cid))
        row["metadata"] = {"annotations": {"topic": {"label": "compensation"}}}
        txn.put(CONVERSATIONS, (tenant, cid), row)


def _table_counts(db_conn, tenant: str, cid: str, *, session_id: str | None = None) -> dict:
    """Row counts for exactly what ``_seed`` wrote for ``cid``.

    Everything is scoped to this conversation (``journal`` counts the snapshot-SDK memory rows),
    and ``sessions`` to the seeded session id — rather than counted tenant-wide. Tenant-wide is
    *correct* today (the ``tenant`` fixture gives every test its own id), but it says "the tenant
    is empty" where the erase contract actually promises "this conversation's rows are gone", and
    it would silently start counting a second conversation's rows the moment a test seeds two.
    With no ``session_id`` the seed writes no ``claude_sessions`` row, so the scoped count is 0.
    """
    with db_conn.read() as view:
        return {
            "events": len(view.prefix(AGUI_EVENTS, tenant, cid)),
            "turns": len(view.prefix(TURNS, tenant, cid)),
            "llm_calls": len(view.prefix(LLM_CALLS, tenant, cid)),
            "sessions": len(view.prefix(CLAUDE_SESSIONS, tenant, session_id)) if session_id else 0,
            "journal": len(view.prefix(MEMORY_JOURNAL, tenant, cid)),
            "conv": int(view.get(CONVERSATIONS, (tenant, cid)) is not None),
        }


def test_the_erase_command_carries_what_the_erase_kept(db_conn, tenant, monkeypatch):
    """The aggregate's erase deletes the whole scope, so anything this side keeps has to travel
    with the command or the two copies quietly disagree (ADR 0063) — which is how a bug report the
    instance scrubbed and kept vanished from the operator console entirely.

    Three kinds of survivor: the gravestone, the scrubbed usage rows, and whatever an extension
    reports keeping.
    """
    cid = "conv-survivors"
    _seed(db_conn, tenant, cid)
    report_id = BugReportStore(db_conn).insert_bug_report(
        tenant,
        user_id="user-1",
        kind="bug",
        description="it invented a number",
        conversation_id=cid,
        include_conversation=True,
    )
    assert report_id is not None
    FeedbackStore(db_conn).upsert_feedback(
        tenant, cid, "m1", user_id="user-1", rating="up", category=None, comment=None, apply_detail=True
    )
    monkeypatch.setattr(db_conn, "outbox_writer", lambda *a, **k: None)  # "an aggregate is configured"

    erase_conversation(db_conn, tenant, cid, extension_erasers=EXTENSION_ERASERS)

    with db_conn.read() as view:
        [(key, envelope)] = [
            (key, row)
            for key, row in view.prefix(REPLICATION_OUTBOX)
            if row["kind"] == "erase" and row["tenant"] == tenant
        ]
    with db_conn.write_sync(CORE.module_id) as txn:  # the outbox outlives a tenant: leave it clean
        txn.delete(REPLICATION_OUTBOX, key)
    carried = {row["table"]: row for row in envelope["rows"]}

    # The gravestone, so the conversation stays listed over there and still opens — with nothing
    # behind it — rather than disappearing from the panel without a word.
    gravestone = carried["core/conversations"]
    assert gravestone["key"] == [tenant, cid]
    assert gravestone["value"]["status"] == "deleted"
    assert gravestone["value"]["user_id"] is None

    # The scrubbed report, under its own module's name so the aggregate puts it back where it came
    # from — de-linked from the conversation, but the words the person wrote are still there.
    report = carried["bugreports/bug_reports"]
    assert report["value"]["conversation_id"] is None
    assert report["value"]["description"] == "it invented a number"

    # The scrubbed rating, so a thumb an operator counted last week is still counted this week.
    thumb = carried["feedback/message_feedback"]
    assert thumb["value"]["rating"] == "up"
    assert thumb["value"]["user_id"] is None

    # And the usage rows, re-keyed to the anonymous tombstone: billing outlives an erasure on both
    # sides or on neither.
    usage = [row for table, row in carried.items() if table == "core/turns"]
    assert usage and usage[0]["key"][1].startswith("deleted:")


def test_erase_tombstone_removes_everything_but_keeps_usage_sums(db_conn, tenant):
    # A deliberately non-hex id. The tombstone is "deleted:" + uuid4().hex[:12], so a hex-shaped id
    # like "c1" can appear inside a random marker by chance (~4% of runs), which made the
    # non-derivability assertion below flaky in a way that looked like a real erasure bug.
    cid = "conv-erase-me"
    _seed(db_conn, tenant, cid, session_id="s1")
    # Pin the pre-state: every count the post-condition drives to 0 must be non-zero first, or a
    # mis-scoped lookup would make the assertion below pass by matching nothing.
    assert _table_counts(db_conn, tenant, cid, session_id="s1") == {
        "events": 2,
        "turns": 1,
        "llm_calls": 1,
        "sessions": 1,
        "journal": 1,
        "conv": 1,
    }

    counts = erase_conversation(db_conn, tenant, cid)  # default: tombstone

    assert counts["conversation"] == 1
    assert counts["turns"] == 1 and counts["llm_calls"] == 1
    after = _table_counts(db_conn, tenant, cid, session_id="s1")
    assert after == {"events": 0, "turns": 0, "llm_calls": 0, "sessions": 0, "journal": 0, "conv": 1}

    with db_conn.read() as view:  # what stays is a gravestone with every identifying field nulled
        gravestone = view.get(CONVERSATIONS, (tenant, cid))
    assert gravestone["status"] == "deleted"
    assert all(gravestone[k] is None for k in ("user_id", "agent_id", "metadata", "title"))

    with db_conn.read() as view:  # the usage rows survive under an anonymous tombstone key
        tombstoned = [(key, row) for key, row in view.prefix(TURNS, tenant) if key[1].startswith("deleted:")]
    tombstone_ids = {key[1] for key, _ in tombstoned}
    assert len(tombstone_ids) == 1
    assert cid not in next(iter(tombstone_ids))  # not derivable from the erased id
    assert sum(row["input_tokens"] for _, row in tombstoned) == 10  # tenant-level sums unchanged


def test_tombstoned_usage_rows_are_scrubbed_to_pure_billing(db_conn, tenant):
    """Exception strings can quote content, raw payloads embed it, a provider response id correlates
    the row with the provider's own logs, and an actor id names a person — none of that may survive a
    tombstone. What is left has to be pure billing: tokens, model, provider, timestamps."""
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c1", owner_user_id="user-1"):
        store.append_usage(
            tenant,
            "c1",
            0,
            "openai",
            "m",
            {"input_tokens": 10, "output_tokens": 5, "status": "error", "error": "user asked: what is X's salary?"},
            actor_user_id="google_bob",
        )
        store.append_llm_calls(
            tenant,
            "c1",
            0,
            [
                {
                    "provider": "openai",
                    "model": "m",
                    "input_tokens": 10,
                    "provider_response_id": "resp_abc123",
                    "agent_id": "hr-agent",
                    "raw": {"prompt": "what is X's salary?"},
                }
            ],
        )

    erase_conversation(db_conn, tenant, "c1")

    with db_conn.read() as view:
        [(_, turn)] = view.prefix(TURNS, tenant)
        [(_, call)] = view.prefix(LLM_CALLS, tenant)
    assert turn["error"] is None and turn["raw"] is None
    # Per-writer attribution is deliberately NOT survivable: it names a person, and the tombstone's
    # whole promise is that nothing links these rows to one.
    assert turn["actor_user_id"] is None
    assert turn["input_tokens"] == 10 and turn["model"] == "m"  # billing survives
    assert call["raw"] is None and call["provider_response_id"] is None and call["agent_id"] is None
    assert call["input_tokens"] == 10 and call["model"] == "m"


def test_erase_deletes_attachment_blobs_but_spares_shared_ones(db_conn, tenant):
    """Transcript payloads reference uploaded bytes as blob:// markers — erasing the transcript
    must empty those lockers too, except ones another conversation still references."""
    blobs = RecordBlobStore(db_conn)
    own_ref = blobs.put(b"private image bytes", "image/png", tenant_id=tenant)
    shared_ref = blobs.put(b"shared image bytes", "image/png", tenant_id=tenant)

    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "doomed"):
        store.append_events(
            tenant,
            "doomed",
            0,
            "r-0",
            [{"type": "CUSTOM", "name": "ragbits.image", "value": {"ref": own_ref}}],
        )
    other = OpenAIAgentsStore(db_conn)
    other.ensure_conversation(tenant, "survivor")
    other.append_items(tenant, "survivor", 0, [{"role": "user", "content": f"see {shared_ref}"}])
    with store.turn(tenant, "doomed2"):
        store.append_events(
            tenant,
            "doomed2",
            0,
            "r-0",
            [{"type": "CUSTOM", "name": "ragbits.image", "value": {"ref": shared_ref}}],
        )

    counts = erase_conversation(db_conn, tenant, "doomed")
    assert counts["attachment_blobs"] == 1  # the private upload is gone with its conversation
    counts2 = erase_conversation(db_conn, tenant, "doomed2")
    assert counts2["attachment_blobs"] == 0  # 'survivor' still references the shared bytes

    with db_conn.read() as view:
        remaining = {key[1] for key, _ in view.prefix(BLOBS, tenant)}
    assert remaining == {shared_ref}


def test_erased_conversation_cannot_be_resurrected_by_a_late_turn(db_conn, tenant):
    """A run that loaded the conversation before the DELETE landed must not recreate it when it
    persists afterwards — the gravestone makes the late turn() raise instead."""
    _seed(db_conn, tenant, "c1")
    erase_conversation(db_conn, tenant, "c1")

    store = AguiStore(db_conn, sdk="pydantic_ai")
    with pytest.raises(ConversationErasedError):
        with store.turn(tenant, "c1"):
            raise AssertionError("the turn body must never run against a gravestone")

    store.set_status(tenant, "c1", "active")  # status writes must not revive it either
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "c1"))["status"] == "deleted"


def test_erase_delete_mode_removes_usage_rows_too(db_conn, tenant):
    _seed(db_conn, tenant, "c1")

    counts = erase_conversation(db_conn, tenant, "c1", usage="delete")

    assert counts["conversation"] == 1 and counts["turns"] == 1
    with db_conn.read() as view:
        assert view.prefix(TURNS, tenant) == []
        assert view.prefix(LLM_CALLS, tenant) == []


def test_erase_is_a_clean_no_op_for_unknown_or_repeated_id(db_conn, tenant):
    _seed(db_conn, tenant, "c1")
    assert erase_conversation(db_conn, tenant, "c1")["conversation"] == 1
    again = erase_conversation(db_conn, tenant, "c1")
    assert again["conversation"] == 0 and again["turns"] == 0
    assert erase_conversation(db_conn, tenant, "nope")["conversation"] == 0


def test_erase_is_tenant_scoped(db_conn, tenant, tenant2):
    _seed(db_conn, tenant, "c1")
    assert erase_conversation(db_conn, tenant2, "c1")["conversation"] == 0  # someone else's id: no-op
    assert _table_counts(db_conn, tenant, "c1")["conv"] == 1  # untouched


def test_erase_touches_only_its_own_journal(db_conn, tenant):
    journal = MemoryJournalStore(db_conn)
    store = AguiStore(db_conn, sdk="pydantic_ai")
    for cid in ("doomed", "live"):
        store.ensure_conversation(tenant, cid)
        journal.append_entry(tenant, cid, b'[{"role": "user", "content": "hello"}]')

    counts = erase_conversation(db_conn, tenant, "doomed")

    assert counts["memory_journal"] == 1
    materialized, _ = journal.materialize(tenant, "live")  # the neighbour's memory is untouched
    assert b"hello" in materialized


def test_dropped_turn_gcs_its_orphan_blobs_but_spares_shared(db_conn, tenant):
    """A turn whose persist is dropped (it targeted an erased gravestone) leaves the blobs it
    dehydrated during the run un-linked — GC them, but spare one whose bytes another live
    conversation still owns (content-addressed dedup)."""
    blobs = RecordBlobStore(db_conn)
    store = AguiStore(db_conn, sdk="stub")

    orphan = blobs.put(b"orphan bytes", "text/plain", tenant_id=tenant)  # only this dropped turn wrote it
    shared = blobs.put(b"shared bytes", "text/plain", tenant_id=tenant)  # also a live conversation's attachment
    store.ensure_conversation(tenant, "live")
    store.link_blobs(tenant, "live", [shared])

    store.ensure_conversation(tenant, "dead")  # the dropped turn's target: an erased gravestone
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, "dead"))
        row["status"] = "deleted"
        txn.put(CONVERSATIONS, (tenant, "dead"), row)

    ctx = TurnContext(
        tenant_id=tenant,
        conversation_id="dead",
        run_input=RunAgentInput(
            thread_id="dead", run_id="r", messages=[], tools=[], context=[], state=None, forwarded_props=None
        ),
        blob_refs=[orphan, shared],
    )
    # A drop is an exception now, not a sentinel (#240): the caller must be able to tell the writer
    # the turn was not saved, and an erase drops it for the same reason a revoke does.
    with pytest.raises(ConversationErasedError):
        _persist_turn(db_conn, "stub", "r", ctx, [], {"status": "active"}, None, "active")

    with pytest.raises(KeyError):  # the orphan blob was GC'd
        blobs.get(orphan, tenant_id=tenant)
    assert blobs.get(shared, tenant_id=tenant)[0] == b"shared bytes"  # the shared one survives


def test_a_dropped_turn_names_its_cause_in_the_log(db_conn, tenant, caplog):
    """The wire code for a dropped turn is deliberately neutral (ADR 0056), so ``cause`` is the ONLY
    place the erase/revoke distinction survives — it is what lets an operator alert on an erase spike
    separately from a revoke spike. Nothing else asserts it, and a refactor that consolidated this
    log line would take the distinction away with every test still green."""
    store = AguiStore(db_conn, sdk="stub")
    store.ensure_conversation(tenant, "dead")
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, "dead"))
        row["status"] = "deleted"
        txn.put(CONVERSATIONS, (tenant, "dead"), row)

    ctx = TurnContext(
        tenant_id=tenant,
        conversation_id="dead",
        run_input=RunAgentInput(
            thread_id="dead", run_id="r", messages=[], tools=[], context=[], state=None, forwarded_props=None
        ),
    )
    with caplog.at_level("INFO"), pytest.raises(ConversationErasedError):
        _persist_turn(db_conn, "stub", "r", ctx, [], {"status": "active"}, None, "active")

    assert "cause=ConversationErasedError" in caplog.text


def test_erase_rejects_unknown_usage_mode(db_conn, tenant):
    with pytest.raises(ValueError, match="tombstone"):
        erase_conversation(db_conn, tenant, "c1", usage="archive")


def test_erase_collects_serve_path_attachments_via_links(db_conn, tenant):
    """Serve-path events carry the download form `/blobs/<sha>` — normalised into the blob-ref
    bookkeeping either way — but the authoritative collection path is the conversation's blob
    *links* (conversation_blobs), which erase must delete along with the transcript."""
    blobs = RecordBlobStore(db_conn)
    ref = blobs.put(b"served attachment bytes", "image/png", tenant_id=tenant)

    store = AguiStore(db_conn, sdk="stub")
    with store.turn(tenant, "served"):
        store.append_events(
            tenant,
            "served",
            0,
            "r-0",
            [
                {
                    "type": "CUSTOM",
                    "name": "ragbits.user_message",
                    "value": {"content": "hi", "attachments": [{"url": f"/blobs/{ref.removeprefix('blob://')}"}]},
                }
            ],
        )
        store.link_blobs(tenant, "served", [ref])

    counts = erase_conversation(db_conn, tenant, "served")
    assert counts["attachment_blobs"] == 1  # collected via the link
    with db_conn.read() as view:
        assert view.prefix(CONVERSATION_BLOBS, tenant) == []  # the links went with the conversation


def test_erase_spares_blob_linked_by_another_conversation(db_conn, tenant):
    """Content-addressed dedup: the same bytes uploaded into two conversations share one blob
    row — erasing one conversation must not empty the other's locker."""
    blobs = RecordBlobStore(db_conn)
    ref = blobs.put(b"shared upload bytes", "image/png", tenant_id=tenant)

    store = AguiStore(db_conn, sdk="stub")
    for cid in ("linked-1", "linked-2"):
        with store.turn(tenant, cid):
            store.link_blobs(tenant, cid, [ref])

    assert erase_conversation(db_conn, tenant, "linked-1")["attachment_blobs"] == 0  # linked-2 survives
    assert blobs.get(ref, tenant_id=tenant)[0] == b"shared upload bytes"
    assert erase_conversation(db_conn, tenant, "linked-2")["attachment_blobs"] == 1  # last link gone


def test_erase_scrubs_but_keeps_message_feedback_ratings(db_conn, tenant):
    """The thumb survives the conversation it was given in, scrubbed the way a retention purge
    already scrubs a rating: the comment goes with the content, the closed-label rating stays,
    and nobody is named. Deleting it outright took the row off the operator's Reports tab the day
    its author cleared their own history (ADR 0064)."""
    _seed(db_conn, tenant, "c-rated")
    FeedbackStore(db_conn).upsert_feedback(
        tenant,
        "c-rated",
        "m1",
        user_id="user-1",
        rating="down",
        category="wrong",
        comment="it invented a number",
        apply_detail=True,
    )

    counts = erase_conversation(db_conn, tenant, "c-rated", extension_erasers=EXTENSION_ERASERS)
    assert counts["message_feedback"] == 1  # scrubbed-in-place, like the bug-report hook's count

    with db_conn.read() as view:
        [(key, rating)] = view.prefix(FEEDBACK, tenant, "c-rated")
    assert key == (tenant, "c-rated", "m1")  # still where it was given, on a gravestone now
    assert rating["rating"] == "down" and rating["category"] == "wrong"  # the measurable part
    assert rating["comment"] is None and rating["user_id"] is None  # the person and their words


def test_erase_scrubs_but_keeps_bug_report(db_conn, tenant):
    """A bug report is an operational record with its own triage lifecycle — erasure scrubs
    every field that links it to (or identifies the filer of) the erased conversation, but the
    record itself, and reports unrelated to this conversation, survive untouched."""
    _seed(db_conn, tenant, "c-reported")
    report_id = BugReportStore(db_conn).insert_bug_report(
        tenant,
        user_id="user-1",
        kind="bug",
        description="it invented a number",
        conversation_id="c-reported",
        include_conversation=True,
        diagnostics={"url": "https://app.example.com/chat"},
    )
    other_id = BugReportStore(db_conn).insert_bug_report(
        tenant, user_id="user-2", kind="feedback", description="add dark mode"
    )

    counts = erase_conversation(db_conn, tenant, "c-reported", extension_erasers=EXTENSION_ERASERS)
    assert counts["bug_reports"] == 1  # scrubbed-in-place count from the extension's hook

    with db_conn.read() as view:
        report = view.get(REPORTS, (tenant, report_id))
    assert report is not None  # the record survives, just de-linked
    assert report["conversation_id"] is None
    assert report["message_id"] is None
    assert report["include_conversation"] is False
    assert report["user_id"] is None
    assert report["description"] == "it invented a number"  # the report itself is untouched
    assert report["diagnostics"] == {"url": "https://app.example.com/chat"}
    assert report["status"] == "new"
    assert report["kind"] == "bug"

    with db_conn.read() as view:  # a report not tied to the erased conversation is untouched
        other = view.get(REPORTS, (tenant, other_id))
    assert other["conversation_id"] is None  # was already app-level, unrelated to c-reported
    assert other["user_id"] == "user-2"


def test_erase_clears_the_message_selection_with_the_consent_it_belongs_to(db_conn, tenant):
    _seed(db_conn, tenant, "c-selected")
    report_id = BugReportStore(db_conn).insert_bug_report(
        tenant,
        user_id="user-1",
        kind="bug",
        description="this answer is wrong",
        conversation_id="c-selected",
        include_conversation=True,
        message_ids=["m1", "m2"],
    )
    with db_conn.read() as view:
        assert view.get(REPORTS, (tenant, report_id))["message_ids"] == ["m1", "m2"]

    erase_conversation(db_conn, tenant, "c-selected", extension_erasers=EXTENSION_ERASERS)

    with db_conn.read() as view:
        report = view.get(REPORTS, (tenant, report_id))
    assert report["message_ids"] == []
    assert report["include_conversation"] is False and report["conversation_id"] is None
    assert report["description"] == "this answer is wrong"


def test_erased_gravestone_rejects_feedback_and_bug_reports_under_null_owner(db_conn, tenant):
    """Erasure nulls the gravestone's user_id, so under real auth the owner predicate already
    fails on None. But under RAGBITS_AUTH_DISABLED (allow_null_owner=True) a None owner passes
    that predicate unconditionally — the liveness guards must also reject on status alone, or a
    stale client could re-rate a message on, attach a bug report to, or leave a stray un-vote
    against a conversation that was just erased."""
    _seed(db_conn, tenant, "c-erased")
    FeedbackStore(db_conn).upsert_feedback(
        tenant, "c-erased", "m1", user_id="user-1", rating="down", category=None, comment=None, apply_detail=True
    )
    erase_conversation(db_conn, tenant, "c-erased", extension_erasers=EXTENSION_ERASERS)

    assert (
        FeedbackStore(db_conn).upsert_feedback(
            tenant,
            "c-erased",
            "m1",
            user_id=None,
            rating="up",
            category=None,
            comment=None,
            apply_detail=True,
            allow_null_owner=True,
        )
        is False
    )
    assert FeedbackStore(db_conn).delete_feedback(tenant, "c-erased", "m1", None, allow_null_owner=True) == 0
    assert (
        BugReportStore(db_conn).insert_bug_report(
            tenant,
            user_id=None,
            kind="bug",
            description="post-erasure attach attempt",
            conversation_id="c-erased",
            include_conversation=True,
            allow_null_owner=True,
        )
        is None
    )

    with db_conn.read() as view:  # the scrubbed rating from before the erase, and nothing new
        [(_, rating)] = view.prefix(FEEDBACK, tenant, "c-erased")
    assert rating["rating"] == "down", "the post-erasure 'up' was refused, not applied"


def test_erase_sweeps_rotated_claude_sessions_by_conversation(db_conn, tenant):
    """If the SDK ever rotates session ids (fork_session), prior sessions' transcripts must still
    be swept: rows written since the conversation tag landed are found through
    ``claude_sessions_by_conv``, and a legacy untagged row is caught by the conversation row's
    current session pointer — the same (conversation OR current session id) predicate as before."""
    store = AguiStore(db_conn, sdk="claude_agent")
    store.ensure_conversation(tenant, "c-rot")
    store.set_provider_session_id(tenant, "c-rot", "s-new")
    # a tagged writer under a rotated-away id
    _append_session(
        db_conn, tenant, {"project_key": "p", "session_id": "s-old"}, [{"uuid": "e-old", "type": "user"}], "c-rot"
    )
    # a legacy (pre-tag) writer under the current id: no conversation_id on its rows
    _append_session(db_conn, tenant, {"project_key": "p", "session_id": "s-new"}, [{"uuid": "e-new", "type": "user"}])

    erase_conversation(db_conn, tenant, "c-rot")

    with db_conn.read() as view:
        assert view.prefix(CLAUDE_SESSIONS, tenant) == []


# --- erase with dependents (ADR 0184) -------------------------------------------------------------
#
# The demo extension is test-only: a conversation "derives from" another when its registry row's
# metadata says so, and the finder answers by reading that. Real extensions answer from their own
# index; core only sees the hook.


def _derived_from(view, tenant: str, source: str) -> list[DependentConversation]:
    return [
        DependentConversation(key[1], "demo", row["title"])
        for key, row in view.prefix(CONVERSATIONS, tenant)
        if (row["metadata"] or {}).get("derived_from") == source
    ]


FINDERS = {"demo": _derived_from}


def _derive(db_conn, tenant: str, cid: str, source: str, *, owner: str = "user-1") -> None:
    _seed(db_conn, tenant, cid, owner=owner)
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, cid))
        row["metadata"] = {"derived_from": source}
        txn.put(CONVERSATIONS, (tenant, cid), row)


def _live(db_conn, tenant: str, cid: str) -> bool:
    with db_conn.read() as view:
        row = view.get(CONVERSATIONS, (tenant, cid))
    return row is not None and row["status"] != "deleted"


def _erase_envelopes(db_conn, tenant: str) -> list[dict]:
    with db_conn.read() as view:
        found = [(key, row) for key, row in view.prefix(REPLICATION_OUTBOX) if row["tenant"] == tenant]
    with db_conn.write_sync(CORE.module_id) as txn:  # the outbox outlives a tenant: leave it clean
        for key, _ in found:
            txn.delete(REPLICATION_OUTBOX, key)
    return [row for _, row in found if row["kind"] == "erase"]


def test_erase_without_the_flag_leaves_the_dependents(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")

    counts = erase_conversation(db_conn, tenant, "src")

    assert counts["conversation"] == 1 and counts["dependent_conversations"] == 0
    assert not _live(db_conn, tenant, "src")
    assert _table_counts(db_conn, tenant, "dep")["events"] == 2
    assert _live(db_conn, tenant, "dep")


def test_erase_with_the_flag_takes_the_dependents_along_in_one_pass(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")
    _derive(db_conn, tenant, "dep-2", "src")
    _seed(db_conn, tenant, "unrelated")
    FeedbackStore(db_conn).upsert_feedback(
        tenant, "dep", "m1", user_id="user-1", rating="up", category=None, comment=None, apply_detail=True
    )

    counts = erase_conversation(db_conn, tenant, "src", extension_erasers=EXTENSION_ERASERS, dependent_finders=FINDERS)

    assert counts["conversation"] == 1
    assert counts["dependent_conversations"] == 2
    assert counts["agui_events"] == 6 and counts["turns"] == 3 and counts["memory_journal"] == 3
    assert counts["message_feedback"] == 1  # the dependent's own extension hook ran
    for cid in ("src", "dep", "dep-2"):
        assert not _live(db_conn, tenant, cid)
        assert _table_counts(db_conn, tenant, cid) == {
            "events": 0,
            "turns": 0,
            "llm_calls": 0,
            "sessions": 0,
            "journal": 0,
            "conv": 1,
        }
    assert _table_counts(db_conn, tenant, "unrelated")["events"] == 2


def test_erase_with_dependents_is_idempotent_and_ignores_gone_dependents(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")
    _derive(db_conn, tenant, "dep-gone", "src")
    erase_conversation(db_conn, tenant, "dep-gone")

    first = erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS)
    again = erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS)

    assert first["dependent_conversations"] == 1
    assert again["conversation"] == 0 and again["dependent_conversations"] == 0


def test_a_cycle_between_source_and_dependent_terminates(db_conn: Database, tenant: str) -> None:
    _derive(db_conn, tenant, "a", "b")
    _derive(db_conn, tenant, "b", "a")

    counts = erase_conversation(db_conn, tenant, "a", dependent_finders=FINDERS)

    assert counts["conversation"] == 1 and counts["dependent_conversations"] == 1
    assert not _live(db_conn, tenant, "a") and not _live(db_conn, tenant, "b")


def test_a_dependents_own_dependents_are_not_followed(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "child", "src")
    _derive(db_conn, tenant, "grandchild", "child")

    counts = erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS)

    assert counts["dependent_conversations"] == 1
    assert not _live(db_conn, tenant, "child")
    assert _live(db_conn, tenant, "grandchild")


def test_too_many_dependents_refuse_the_whole_erase(db_conn: Database, tenant: str, monkeypatch) -> None:
    monkeypatch.setattr(retention, "MAX_ERASE_DEPENDENTS", 2)
    _seed(db_conn, tenant, "src")
    for n in range(3):
        _derive(db_conn, tenant, f"dep-{n}", "src")

    with pytest.raises(ErasureRefused):
        erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS)

    assert _live(db_conn, tenant, "src") and _table_counts(db_conn, tenant, "src")["events"] == 2
    assert all(_live(db_conn, tenant, f"dep-{n}") for n in range(3))


def test_ids_a_hook_names_that_are_gone_do_not_count_toward_the_bound(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")
    stale = [DependentConversation(f"gone-{n}", "demo") for n in range(MAX_ERASE_DEPENDENTS + 1)]

    counts = erase_conversation(
        db_conn, tenant, "src", dependent_finders={"stale": lambda *_: stale, "demo": _derived_from}
    )

    assert counts["dependent_conversations"] == 1
    assert not _live(db_conn, tenant, "src") and not _live(db_conn, tenant, "dep")


def test_a_dependents_hook_is_handed_a_view_that_cannot_write(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    seen: list[object] = []

    def finder(view, tenant_id: str, cid: str) -> list[DependentConversation]:
        seen.append(view)
        return []

    erase_conversation(db_conn, tenant, "src", dependent_finders={"demo": finder})

    assert len(seen) == 1 and not isinstance(seen[0], WriteView)
    assert not hasattr(seen[0], "put")


def test_a_failing_hook_on_a_dependent_rolls_the_source_back_too(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src", session_id="s1")
    _derive(db_conn, tenant, "dep", "src")
    before = {cid: _table_counts(db_conn, tenant, cid) for cid in ("src", "dep")}
    before["src"] = _table_counts(db_conn, tenant, "src", session_id="s1")

    def explode_on_dependent(view, tenant_id: str, cid: str) -> dict[str, int]:
        if cid == "dep":
            raise RuntimeError("the extension's sweep failed")
        return {}

    with pytest.raises(RuntimeError, match="sweep failed"):
        erase_conversation(
            db_conn,
            tenant,
            "src",
            extension_erasers={"demo": explode_on_dependent},
            dependent_finders=FINDERS,
        )

    assert _table_counts(db_conn, tenant, "src", session_id="s1") == before["src"]
    assert _table_counts(db_conn, tenant, "dep") == before["dep"]
    assert _live(db_conn, tenant, "src") and _live(db_conn, tenant, "dep")


def test_a_failing_hook_on_the_source_rolls_back_without_dependents_too(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")

    def explode(view, tenant_id: str, cid: str) -> dict[str, int]:
        raise RuntimeError("the extension's sweep failed")

    with pytest.raises(RuntimeError):
        erase_conversation(db_conn, tenant, "src", extension_erasers={"demo": explode})

    assert _live(db_conn, tenant, "src") and _table_counts(db_conn, tenant, "src")["events"] == 2


def test_a_dependent_of_another_owner_refuses_the_whole_erase(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "mine", "src")
    _derive(db_conn, tenant, "strangers", "src", owner="user-2")

    with pytest.raises(ErasureRefused):
        erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS)

    for cid in ("src", "mine", "strangers"):
        assert _live(db_conn, tenant, cid) and _table_counts(db_conn, tenant, cid)["events"] == 2


def test_a_dependent_id_is_resolved_in_the_sources_tenant_only(db_conn: Database, tenant: str, tenant2: str) -> None:
    _seed(db_conn, tenant, "src")
    _seed(db_conn, tenant2, "dep")  # same id, someone else's tenant
    named = [DependentConversation("dep", "demo")]

    counts = erase_conversation(db_conn, tenant, "src", dependent_finders={"demo": lambda *_: named})

    assert counts["dependent_conversations"] == 0
    assert _live(db_conn, tenant2, "dep")


def test_every_erased_conversation_gets_its_own_erase_envelope(db_conn: Database, tenant: str, monkeypatch) -> None:
    monkeypatch.setattr(db_conn, "outbox_writer", lambda *a, **k: None)  # "an aggregate is configured"
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")

    erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS)

    envelopes = _erase_envelopes(db_conn, tenant)
    assert sorted(envelope["conversation_id"] for envelope in envelopes) == ["dep", "src"]
    for envelope in envelopes:
        gravestones = [row for row in envelope["rows"] if row["table"] == "core/conversations"]
        assert [row["key"] for row in gravestones] == [[tenant, envelope["conversation_id"]]]


def test_a_fingerprint_of_another_set_refuses_the_whole_erase(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")
    shown = dependents_fingerprint([DependentConversation("dep", "demo")])
    _derive(db_conn, tenant, "dep-late", "src")

    with pytest.raises(ErasureRefused, match="changed since"):
        erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS, dependents_fingerprint=shown)

    assert all(_live(db_conn, tenant, cid) for cid in ("src", "dep", "dep-late"))


def test_a_fingerprint_does_not_turn_a_gone_source_into_a_refusal(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src")
    shown = dependents_fingerprint([DependentConversation("dep", "demo")])
    erase_conversation(db_conn, tenant, "src")

    counts = erase_conversation(db_conn, tenant, "src", dependent_finders=FINDERS, dependents_fingerprint=shown)

    assert counts["conversation"] == 0 and counts["dependent_conversations"] == 0


def test_the_fingerprint_names_the_set_not_its_order(db_conn: Database, tenant: str) -> None:
    a, b = DependentConversation("a", "x"), DependentConversation("b", "y", "a title")

    assert dependents_fingerprint([a, b]) == dependents_fingerprint([b, a])
    assert dependents_fingerprint([a]) != dependents_fingerprint([a, b])


def test_an_ownership_rule_decides_whose_a_dependent_is(db_conn: Database, tenant: str) -> None:
    _seed(db_conn, tenant, "src")
    _derive(db_conn, tenant, "dep", "src", owner="user-2")

    counts = erase_conversation(
        db_conn, tenant, "src", dependent_finders=FINDERS, dependents_owned=lambda uid: uid in ("user-1", "user-2")
    )

    assert counts["dependent_conversations"] == 1
