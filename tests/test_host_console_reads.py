"""The host's console reads (ADR 0127, T12): every console read answered from the host's record.

Three layers, separated the way ``test_analytics.py`` separates its three:

- **The operations**, against a real store through the shared ``storage_db`` fixture — redb, SQLite
  and, with ``RAGBITS_TEST_POSTGRES_DSN``, PostgreSQL. What they have to get right is key prefixes,
  filtering-before-paging, and the states a row records about its own content.
- **The encrypted store**, the same fixture with a value codec installed: a host that cannot decode
  its own record must say so rather than answer an empty page, which is the one failure that would
  reach an operator as "this project has no conversations".
- **The routes**, through ``TestClient``, on both sides of the gate. A gate tested only on the allow
  side is not tested, so every scope is proved to open exactly one route family and no other.

The inventory (``docs/migration/storage-ownership-inventory.md`` §4) lists five console consumers of
the launcher's aggregate read side: analytics facts and pulse, the conversation index/transcript/blob,
reports, the Access tab's per-user usage, and the operator's generic table read.
:func:`test_every_inventoried_console_read_has_a_host_operation` is the check that each one has an
equivalent here.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.history.blobs import BLOB_SCHEME
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOBS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CORE_SCHEMA,
    LLM_CALLS,
    TURNS,
)
from rb2.host import console_reads as reads
from rb2.serve import console_reads as routes
from rb2.analytics.conversations import ConversationFact, conversation_fact, label_column
from rb2.db import Database, apply_schemas, values

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)

TENANT = "acme.example"
OTHER_TENANT = "beta.example"

#: A blob that is linked, and one that is only mentioned — the distinction the whole blob route
#: turns on.
LINKED_DIGEST = "a" * 64
MENTIONED_DIGEST = "b" * 64


def _conversation(**overrides) -> dict:
    row = {
        "sdk": "travel",
        "user_id": "alice",
        "agent_id": "travel",
        "status": "active",
        "title": "Trip to Porto",
        "metadata": {},
        "created_at": NOW - timedelta(hours=2),
        "updated_at": NOW - timedelta(hours=1),
    }
    row.update(overrides)
    return row


def _turn(**overrides) -> dict:
    row = {
        "sdk": "travel",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "actor_user_id": "alice",
        "input_tokens": 100,
        "output_tokens": 20,
        "cached_tokens": None,
        "total_tokens": None,
        "tool_calls": 1,
        "latency_ms": 500,
        "status": "ok",
        "created_at": NOW - timedelta(hours=1),
    }
    row.update(overrides)
    return row


def _event(event_type: str, event: dict, turn_index: int = 0) -> dict:
    return {"turn_index": turn_index, "event_type": event_type, "event": event, "created_at": NOW}


def _seed(db: Database) -> None:
    """One project's record: two tenants, four conversations, one of each content state."""
    with db.write_sync() as txn:
        # A readable conversation with a turn, a model call and a replayable event log.
        txn.put(CONVERSATIONS, (TENANT, "c1"), _conversation())
        txn.put(TURNS, (TENANT, "c1", 0, 0), _turn())
        txn.put(
            LLM_CALLS,
            (TENANT, "c1", 0, 0),
            {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "input_tokens": 100,
                "output_tokens": 20,
                "created_at": NOW - timedelta(hours=1),
            },
        )
        txn.put(
            AGUI_EVENTS,
            (TENANT, "c1", 0),
            _event("CUSTOM", {"name": "ragbits.user_message", "value": {"text": "hello"}}),
        )
        txn.put(AGUI_EVENTS, (TENANT, "c1", 1), _event("TEXT_MESSAGE_START", {"messageId": "m1"}))
        txn.put(AGUI_EVENTS, (TENANT, "c1", 2), _event("TOOL_CALL_START", {"toolCallId": "t1"}))
        txn.put(
            AGUI_EVENTS,
            (TENANT, "c1", 3),
            _event("TEXT_MESSAGE_START", {"messageId": "m2"}, turn_index=1),
        )
        # The blob the conversation links, and one it only mentions.
        for digest, row in (
            (LINKED_DIGEST, {"link": True, "mention": False, "created_at": NOW}),
            (MENTIONED_DIGEST, {"link": False, "mention": True, "created_at": NOW}),
        ):
            txn.put(CONVERSATION_BLOBS, (TENANT, "c1", f"{BLOB_SCHEME}{digest}"), row)
            txn.put(
                BLOBS,
                (TENANT, f"{BLOB_SCHEME}{digest}"),
                {"media_type": "image/png", "byte_size": 3, "data": b"abc", "created_at": NOW},
            )

        # A gravestone (ADR 0041) and a purged conversation (ADR 0061), both still listed.
        txn.put(
            CONVERSATIONS,
            (TENANT, "c2"),
            _conversation(status="deleted", title=None, updated_at=NOW - timedelta(hours=3)),
        )
        txn.put(
            CONVERSATIONS,
            (TENANT, "c3"),
            _conversation(
                title="Purged",
                replay_removed_at=NOW - timedelta(days=1),
                replay_removal_reason="retention",
                updated_at=NOW - timedelta(hours=4),
            ),
        )
        # A second tenant, so every read can be asked to narrow — and proved not to by default.
        txn.put(
            CONVERSATIONS,
            (OTHER_TENANT, "c9"),
            _conversation(user_id="bob", title="Other tenant", updated_at=NOW),
        )
        txn.put(TURNS, (OTHER_TENANT, "c9", 0, 0), _turn(actor_user_id="bob"))


def _seed_reports(db: Database) -> None:
    with db.write_sync() as txn:
        txn.create_table(reads.BUG_REPORTS_TABLE)
        txn.create_table(reads.MESSAGE_FEEDBACK_TABLE)
        txn.put(
            reads.BUG_REPORTS_TABLE,
            (TENANT, 1),
            {
                "kind": "bug",
                "category": "wrong-answer",
                "status": "new",
                "description": "it said Porto is in Spain",
                "user_id": "alice",
                "conversation_id": "c1",
                "include_conversation": True,
                "diagnostics": {"agent": "travel"},
                "created_at": NOW - timedelta(minutes=10),
                "updated_at": NOW - timedelta(minutes=10),
            },
        )
        txn.put(
            reads.MESSAGE_FEEDBACK_TABLE,
            (TENANT, "c1", "m1"),
            {
                "rating": "down",
                "comment": "not helpful",
                "category": "accuracy",
                "user_id": "alice",
                "created_at": NOW - timedelta(minutes=5),
                "updated_at": NOW - timedelta(minutes=5),
            },
        )


@pytest.fixture
def db(storage_db: Database) -> Database:
    apply_schemas(storage_db, {"core": CORE_SCHEMA})
    _seed(storage_db)
    return storage_db


# -- the operations ------------------------------------------------------------------------------


def test_every_inventoried_console_read_has_a_host_operation(db) -> None:
    """Inventory §4: five console consumers of the aggregate read side, each with an equivalent."""
    answered = reads.capabilities(db)
    assert set(answered["operations"]) == {
        # analytics.rs — facts and pulse (and `knows_project`, which this probe itself answers)
        "analytics.facts",
        "analytics.pulse",
        # admin.rs — the Access tab's per-user usage
        "analytics.users",
        # admin.rs — the operator's generic table read (inventory §8 item 2, kept as a
        # privileged host inspection route)
        "analytics.tables",
        # conversation.rs — the listing, the transcript, and the link-gated blob
        "conversations.list",
        "conversations.read",
        "conversations.blob",
        # reports.rs
        "reports.list",
    }
    assert answered["source"] == "host"
    assert answered["contract"] == reads.CONTRACT_VERSION
    # The probe answers whether a reporting table exists at all, without reading one.
    assert answered["reports_installed"] == {"bug_reports": False, "message_feedback": False}
    assert answered["limits"]["conversations"] == {"default": reads.PAGE_DEFAULT, "max": reads.PAGE_MAX}


def test_analytics_facts_read_every_tenant_and_narrow_on_request(db) -> None:
    every = reads.analytics_facts(db)
    assert every["scope"]["all_tenants"] is True
    assert every["scope"]["source"] == "host"
    assert {row["tenant_id"] for row in every["conversations"]} == {TENANT, OTHER_TENANT}

    narrowed = reads.analytics_facts(db, tenant_id=TENANT)
    assert narrowed["scope"]["all_tenants"] is False
    assert narrowed["scope"]["tenant_id"] == TENANT
    assert {row["tenant_id"] for row in narrowed["conversations"]} == {TENANT}


def test_a_facts_limit_outside_the_contract_is_refused(db) -> None:
    for limit in (0, -1, reads.MAX_LIMIT + 1):
        with pytest.raises(ValueError, match="limit must be between"):
            reads.analytics_facts(db, limit=limit)


def test_naming_no_agent_reads_every_agent(db) -> None:
    """``None`` is "every agent", and an empty list is a filter that matches nothing. Collapsing
    the two would make a caller that named no agent read an empty project."""
    assert reads.analytics_facts(db)["conversations"]
    assert reads.analytics_facts(db, agents=["travel"])["conversations"]
    assert reads.analytics_facts(db, agents=[])["conversations"] == []


def test_the_pulse_and_per_user_usage_fold_the_same_scan(db) -> None:
    pulse = reads.analytics_pulse(db, now=NOW)
    assert pulse["source"] == "host"
    # Three, not two: the shared scan (ADR 0077) counts a turn index that only the event log
    # reached — c1's second turn — exactly as the launcher's aggregate did. Parity means keeping
    # that, not tidying it away here.
    assert pulse["totals"]["turns"] == 3

    usage = reads.analytics_users(db, now=NOW)
    assert usage["source"] == "host"
    by_user = {row["user_id"]: row for row in usage["users"]}
    # Spend follows the turn's actor, and a conversation's owner is a measure of its own.
    assert set(by_user) == {"alice", "bob"}
    assert by_user["alice"]["turns"] == 1
    assert by_user["bob"]["turns"] == 1
    assert by_user["alice"]["conversations_owned"] >= 1
    # The event-log-only turn has no actor, so it lands in the unattributed row rather than being
    # charged to the conversation's owner.
    assert usage["unattributed"]["turns"] == 1


def test_the_listing_filters_the_whole_record_before_it_cuts_the_page(db) -> None:
    first = reads.list_conversations(db, reads.ListQuery(limit=2))
    assert first["total"] == 4
    assert first["limit"] == 2
    assert [row["conversation_id"] for row in first["conversations"]] == ["c9", "c1"]

    second = reads.list_conversations(db, reads.ListQuery(limit=2, offset=2))
    # `total` describes the filtered set, so page two can tell whether there is a page three.
    assert second["total"] == 4
    assert [row["conversation_id"] for row in second["conversations"]] == ["c2", "c3"]

    # A window older than the newest page still finds its rows, because the filter ran first.
    windowed = reads.list_conversations(
        db, reads.ListQuery(window=reads.Window(from_day="2026-08-01", to_day="2026-08-01"))
    )
    assert windowed["total"] == 4
    empty = reads.list_conversations(
        db, reads.ListQuery(window=reads.Window(from_day="2026-09-01", to_day="2026-09-02"))
    )
    assert empty["total"] == 0
    assert empty["conversations"] == []


def test_the_listing_searches_id_title_and_owner_and_narrows_by_tenant(db) -> None:
    found = reads.list_conversations(db, reads.ListQuery(search="porto"))
    assert [row["conversation_id"] for row in found["conversations"]] == ["c1"]
    assert reads.list_conversations(db, reads.ListQuery(search="BOB"))["total"] == 1
    assert reads.list_conversations(db, reads.ListQuery(search="c3"))["total"] == 1

    narrowed = reads.list_conversations(db, reads.ListQuery(tenant_id=OTHER_TENANT))
    assert narrowed["tenant_id"] == OTHER_TENANT
    assert [row["conversation_id"] for row in narrowed["conversations"]] == ["c9"]


def test_a_row_says_what_became_of_its_own_content(db) -> None:
    listed = {row["conversation_id"]: row for row in reads.list_conversations(db, reads.ListQuery())["conversations"]}
    # An erased conversation is listed rather than hidden (ADR 0063); a purged one is marked.
    assert listed["c1"]["content"] == reads.STATE_READABLE
    assert listed["c2"]["content"] == reads.STATE_ERASED
    assert listed["c3"]["content"] == reads.STATE_PURGED


def test_a_transcript_folds_turns_and_an_unknown_id_is_not_an_empty_one(db) -> None:
    payload = reads.read_conversation(db, TENANT, "c1")
    assert payload["content"]["state"] == reads.STATE_READABLE
    assert payload["owned"] is False and payload["permission"] == "read"
    assert [turn["turn_index"] for turn in payload["turns"]] == [0, 1]
    # The log-only user-message event is lifted into `user`; everything else replays as it went
    # over the wire.
    assert payload["turns"][0]["user"] == {"text": "hello"}
    assert [event["messageId"] for event in payload["turns"][1]["events"]] == ["m2"]
    # The launcher stamps `agent` and `asset_base`: the host does not know the project's name.
    assert "agent" not in payload and "asset_base" not in payload

    assert reads.read_conversation(db, TENANT, "nope") is None
    assert reads.read_conversation(db, "no.such.tenant", "c1") is None


def test_an_erased_conversation_opens_onto_its_gravestone(db) -> None:
    payload = reads.read_conversation(db, TENANT, "c2")
    assert payload is not None
    assert payload["content"]["state"] == reads.STATE_ERASED
    assert payload["turns"] == []

    purged = reads.read_conversation(db, TENANT, "c3")
    assert purged["content"]["state"] == reads.STATE_PURGED
    assert purged["content"]["removal_reason"] == "retention"
    assert purged["content"]["removed_at"] is not None


def test_a_blob_is_served_only_where_the_record_carries_a_link(db) -> None:
    found = reads.read_conversation_blob(db, TENANT, "c1", LINKED_DIGEST)
    assert found == (b"abc", "image/png")
    # A mention exists for GC and grants nothing; a digest from another conversation, a digest that
    # is not one, and an unknown one are all the same answer — a reader learns nothing.
    assert reads.read_conversation_blob(db, TENANT, "c1", MENTIONED_DIGEST) is None
    assert reads.read_conversation_blob(db, TENANT, "c3", LINKED_DIGEST) is None
    assert reads.read_conversation_blob(db, TENANT, "c1", "c" * 64) is None
    assert reads.read_conversation_blob(db, TENANT, "c1", "not-a-digest") is None


def test_the_table_browser_pages_in_key_order_and_refuses_what_it_does_not_know(db) -> None:
    first = reads.browse_table(db, "conversations", limit=2)
    assert first["source"] == "host"
    assert len(first["rows"]) == 2
    assert first["next"] is not None

    cursor = reads.parse_cursor(json.dumps(first["next"]))
    second = reads.browse_table(db, "conversations", after=cursor, limit=2)
    assert [row["key"] for row in second["rows"]] != [row["key"] for row in first["rows"]]

    # `tool_calls` is a view over the event log, not a table.
    calls = reads.browse_table(db, "tool_calls")
    assert {row["value"]["event_type"] for row in calls["rows"]} == {"TOOL_CALL_START"}

    # A table the browser does not know is "unknown", not served: the console names a history
    # table, never an arbitrary namespace.
    assert reads.browse_table(db, "replication_outbox") is None
    assert reads.browse_table(db, "auth/sessions") is None
    with pytest.raises(ValueError, match="limit must be between"):
        reads.browse_table(db, "conversations", limit=reads.TABLE_PAGE_MAX + 1)


def test_a_browsed_row_summarises_bytes_rather_than_shipping_them(db) -> None:
    rows = reads.browse_table(db, "blobs")["rows"]
    assert rows
    assert all(row["value"]["data"] == {"binary_bytes": 3} for row in rows)


@pytest.mark.parametrize(
    "cursor",
    [
        "not json",
        "{}",
        "[]",
        '["a", {"b": 1}]',
        json.dumps(list(range(reads.CURSOR_MAX_PARTS + 1))),
        '"' + "x" * 5000 + '"',
    ],
)
def test_a_cursor_that_is_not_a_stored_key_is_refused(cursor) -> None:
    with pytest.raises(reads.InvalidCursor):
        reads.parse_cursor(cursor)


def test_reports_say_uninstalled_rather_than_empty(db) -> None:
    """Uninstalled and empty are different answers: "nobody has filed anything" is not "nothing
    here could receive a report"."""
    empty = reads.list_reports(db, reads.ReportQuery())
    assert empty["installed"] is False
    assert empty["reports"] == []

    _seed_reports(db)
    listed = reads.list_reports(db, reads.ReportQuery())
    assert listed["installed"] is True
    assert listed["total"] == 2
    # Newest first, across both tables.
    assert [row["source"] for row in listed["reports"]] == ["rating", "report"]
    rating, report = listed["reports"]
    assert rating["kind"] == reads.KIND_THUMBS_DOWN
    assert rating["id"] == "c1/m1"
    # Nobody was asked whether the team may read this conversation, so it is null, not false.
    assert rating["include_conversation"] is None
    assert report["kind"] == "bug" and report["include_conversation"] is True
    assert report["id"] == "1"


def test_a_report_row_counts_the_messages_its_filer_selected(db) -> None:
    _seed_reports(db)
    with db.write_sync() as txn:
        row = txn.get(reads.BUG_REPORTS_TABLE, (TENANT, 1))
        txn.put(reads.BUG_REPORTS_TABLE, (TENANT, 1), {**row, "message_ids": ["m1", "m2", "m3"]})
        txn.put(reads.BUG_REPORTS_TABLE, (TENANT, 2), {**row, "message_ids": []})
    rating, selected, whole = None, None, None
    for listed in reads.list_reports(db, reads.ReportQuery())["reports"]:
        if listed["source"] == "rating":
            rating = listed
        elif listed["id"] == "1":
            selected = listed
        else:
            whole = listed
    assert selected["selected_message_count"] == 3 and selected["include_conversation"] is True
    assert whole["selected_message_count"] == 0
    assert rating["selected_message_count"] == 0


def test_a_report_row_names_the_excerpt_its_filer_shared(db) -> None:
    _seed_reports(db)

    def report() -> dict:
        return next(row for row in reads.list_reports(db, reads.ReportQuery())["reports"] if row["source"] == "report")

    assert report()["excerpt_conversation_id"] is None
    with db.write_sync() as txn:
        row = txn.get(reads.BUG_REPORTS_TABLE, (TENANT, 1))
        txn.put(reads.BUG_REPORTS_TABLE, (TENANT, 1), {**row, "message_ids": ["m1"], "excerpt_conversation_id": "x1"})
    assert report()["excerpt_conversation_id"] == "x1"


def test_a_report_filed_before_selections_existed_counts_no_messages(db) -> None:
    _seed_reports(db)
    (report,) = [row for row in reads.list_reports(db, reads.ReportQuery())["reports"] if row["source"] == "report"]
    assert report["selected_message_count"] == 0


def test_no_kind_filter_and_an_empty_one_are_different_filters(db) -> None:
    _seed_reports(db)
    assert reads.list_reports(db, reads.ReportQuery(kinds=None))["total"] == 2
    assert reads.list_reports(db, reads.ReportQuery(kinds=[]))["total"] == 0
    assert reads.list_reports(db, reads.ReportQuery(kinds=["bug"]))["total"] == 1
    paged = reads.list_reports(db, reads.ReportQuery(limit=1))
    assert paged["total"] == 2 and len(paged["reports"]) == 1


# -- the encrypted store -------------------------------------------------------------------------


class _BoundCodec:
    """An inspectable at-rest transformation bound to the row it wraps — `test_value_codec`'s."""

    def encode(self, table: str, key: bytes, value: bytes) -> bytes:
        return values.dumps({"table": table, "key": key, "payload": value[::-1]})

    def decode(self, table: str, key: bytes, value: bytes) -> bytes:
        envelope = values.loads(value)
        if envelope.get("table") != table or envelope.get("key") != key:
            raise ValueError("invalid row binding")
        return envelope["payload"][::-1]


@pytest.fixture
def encrypted_db(storage_db: Database) -> Database:
    """The same store with a codec installed, which is how an encrypted deployment opens it."""
    storage_db._codec = _BoundCodec()
    apply_schemas(storage_db, {"core": CORE_SCHEMA})
    _seed(storage_db)
    return storage_db


def test_every_read_works_over_an_encrypted_store(encrypted_db) -> None:
    db = encrypted_db
    assert reads.list_conversations(db, reads.ListQuery())["total"] == 4
    assert reads.read_conversation(db, TENANT, "c1")["turns"][0]["user"] == {"text": "hello"}
    assert reads.read_conversation_blob(db, TENANT, "c1", LINKED_DIGEST) == (b"abc", "image/png")
    assert reads.analytics_facts(db)["conversations"]
    assert reads.browse_table(db, "conversations")["rows"]


def test_a_record_the_host_cannot_decode_is_refused_not_answered_empty(encrypted_db) -> None:
    """A host opened with the wrong key must say so. Answering an empty page would tell the
    console this project has no conversations, which is a different and wrong answer."""
    db = encrypted_db
    db._codec = _RefusingCodec()
    for read in (
        lambda: reads.list_conversations(db, reads.ListQuery()),
        lambda: reads.read_conversation(db, TENANT, "c1"),
        lambda: reads.browse_table(db, "conversations"),
        lambda: reads.analytics_facts(db),
    ):
        with pytest.raises(reads.RecordUndecodable) as refused:
            read()
        assert refused.value.table


class _RefusingCodec(_BoundCodec):
    """A key that cannot open this store — what a misconfigured host holds."""

    def decode(self, table: str, key: bytes, value: bytes) -> bytes:
        raise ValueError("wrong key")


# -- the routes ----------------------------------------------------------------------------------


@pytest.fixture
def client(db, launcher: Launcher) -> TestClient:
    app = FastAPI()
    app.include_router(routes.console_reads_router())
    app.state.db = db
    return TestClient(app)


#: Every route of the surface, with the one scope that opens it. The table is the test: a route
#: added without a scope beside it here is a route nobody proved the gate on.
ROUTES = [
    ("/api/host/capabilities", routes.SCOPE_ANALYTICS),
    ("/api/host/analytics/facts", routes.SCOPE_ANALYTICS),
    ("/api/host/analytics/pulse", routes.SCOPE_ANALYTICS),
    ("/api/host/analytics/users", routes.SCOPE_ANALYTICS),
    ("/api/host/inspect/tables/conversations", routes.SCOPE_INSPECT),
    ("/api/host/conversations", routes.SCOPE_CONVERSATIONS),
    (f"/api/host/conversations/{TENANT}/c1", routes.SCOPE_CONVERSATIONS),
    (f"/api/host/conversations/{TENANT}/c1/blobs/{LINKED_DIGEST}", routes.SCOPE_CONVERSATIONS),
    ("/api/host/reports", routes.SCOPE_REPORTS),
]

ALL_SCOPES = [
    routes.SCOPE_ANALYTICS,
    routes.SCOPE_CONVERSATIONS,
    routes.SCOPE_REPORTS,
    routes.SCOPE_INSPECT,
]


@pytest.mark.parametrize(("path", "scope"), ROUTES)
def test_the_launcher_reads_every_route_with_its_own_scope(client, launcher, path, scope) -> None:
    assert client.get(path, headers=launcher.headers(scope)).status_code == 200


@pytest.mark.parametrize(("path", "scope"), ROUTES)
def test_a_token_for_one_surface_is_not_a_credential_for_another(client, launcher, path, scope) -> None:
    for other in ALL_SCOPES:
        if other == scope:
            continue
        assert client.get(path, headers=launcher.headers(other)).status_code == 401
    # The scopes of the *other* launcher-only surfaces do not open these either.
    for foreign in ("analytics", "admin", "permissions-read"):
        assert client.get(path, headers=launcher.headers(foreign)).status_code == 401


@pytest.mark.parametrize(("path", "scope"), ROUTES)
def test_nothing_but_a_launcher_signature_opens_these_routes(client, launcher, path, scope) -> None:
    assert client.get(path).status_code == 401
    assert client.get(path, headers={HEADER: "not-a-token"}).status_code == 401
    # A token minted for a sibling instance, and one that has expired: the audience and the
    # lifetime are both checked, which is what stops a project relaying a token it was handed.
    assert client.get(path, headers=launcher.headers(scope, aud="other--red-0")).status_code == 401
    assert client.get(path, headers=launcher.headers(scope, lifetime=-120)).status_code == 401


def test_the_routes_carry_the_operations_answers(client, launcher) -> None:
    listing = client.get(
        "/api/host/conversations",
        params={"limit": 2, "offset": 1},
        headers=launcher.headers(routes.SCOPE_CONVERSATIONS),
    ).json()
    assert listing["total"] == 4
    assert listing["offset"] == 1 and listing["limit"] == 2
    assert [row["conversation_id"] for row in listing["conversations"]] == ["c1", "c2"]

    facts = client.get(
        "/api/host/analytics/facts",
        params={"tenant_id": TENANT},
        headers=launcher.headers(routes.SCOPE_ANALYTICS),
    ).json()
    assert facts["scope"]["tenant_id"] == TENANT
    assert facts["scope"]["all_tenants"] is False
    assert facts["scope"]["source"] == "host"


def test_a_blob_is_served_as_a_forced_download(client, launcher) -> None:
    headers = launcher.headers(routes.SCOPE_CONVERSATIONS)
    answer = client.get(f"/api/host/conversations/{TENANT}/c1/blobs/{LINKED_DIGEST}", headers=headers)
    assert answer.content == b"abc"
    assert answer.headers["content-type"] == "image/png"
    # The media type is client-supplied, so an uploaded SVG must never render inline here.
    assert answer.headers["content-disposition"] == "attachment"
    assert answer.headers["x-content-type-options"] == "nosniff"
    # A blob the conversation only mentions is not one it may hand out.
    mentioned = client.get(f"/api/host/conversations/{TENANT}/c1/blobs/{MENTIONED_DIGEST}", headers=headers)
    assert mentioned.status_code == 404


def test_what_the_host_does_not_hold_is_not_an_empty_answer(client, launcher) -> None:
    conversations = launcher.headers(routes.SCOPE_CONVERSATIONS)
    assert client.get(f"/api/host/conversations/{TENANT}/nope", headers=conversations).status_code == 404
    inspect = launcher.headers(routes.SCOPE_INSPECT)
    assert client.get("/api/host/inspect/tables/auth-sessions", headers=inspect).status_code == 404
    assert client.get("/api/host/inspect/tables/conversations?after=nonsense", headers=inspect).status_code == 422
    assert client.get("/api/host/conversations?limit=100000", headers=conversations).status_code == 422


def test_a_server_with_no_open_store_says_so(launcher) -> None:
    app = FastAPI()
    app.include_router(routes.console_reads_router())
    app.state.db = None
    answer = TestClient(app).get("/api/host/conversations", headers=launcher.headers(routes.SCOPE_CONVERSATIONS))
    assert answer.status_code == 503


# --- naming a conversation's owner (ADR 0145) ----------------------------------------------------


def _with_directory(db: Database) -> None:
    """The project's own access directory, as `rb2-auth` writes it.

    Created by hand rather than through that extension: this module tests the host's reads, and the
    table is discoverable by name in the store either way — which is the property the join relies on
    (core never imports an extension distribution).
    """
    with db.write_sync() as txn:
        txn.create_table(reads.DIRECTORY_TABLE)
        txn.put(reads.DIRECTORY_TABLE, ("alice",), {"name": "Ada Lovelace", "email": "ada@corp.example"})
        txn.put(reads.DIRECTORY_TABLE, ("nameless",), {"email": "nemo@corp.example"})


def test_the_listing_names_its_owners_only_when_asked(db) -> None:
    """Off by default and asked for per read, because whether the caller may be told who these
    people are is the launcher's question to answer, not the host's: a signed token proves the call
    came from the launcher, never which operator is behind it."""
    _with_directory(db)

    anonymous = reads.list_conversations(db, reads.ListQuery(limit=10))
    assert all("user_name" not in row for row in anonymous["conversations"])
    # The id is still there — the honest answer, not a blank.
    assert any(row["user_id"] == "alice" for row in anonymous["conversations"])

    named = reads.list_conversations(db, reads.ListQuery(limit=10, owners=True))
    by_owner = {row["conversation_id"]: row for row in named["conversations"]}
    mine = next(row for row in by_owner.values() if row["user_id"] == "alice")
    assert mine["user_name"] == "Ada Lovelace"
    assert mine["user_email"] == "ada@corp.example"


def test_a_directory_row_with_no_name_is_not_given_one(db) -> None:
    """A row may carry a name, an address, or neither. What to show when it carries nothing is the
    console's decision — inventing one here would put a made-up name under a column an operator
    reads as fact."""
    _with_directory(db)
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (TENANT, "c-nameless"), _conversation(user_id="nameless"))

    named = reads.list_conversations(db, reads.ListQuery(limit=10, owners=True))
    row = next(row for row in named["conversations"] if row["user_id"] == "nameless")

    assert row["user_name"] is None
    assert row["user_email"] == "nemo@corp.example"


def test_an_owner_the_directory_does_not_know_keeps_the_bare_id(db) -> None:
    """An embed token, the no-auth development principal, an account somebody removed: the
    id is the only true thing known about them, so it is what the row carries."""
    _with_directory(db)

    named = reads.list_conversations(db, reads.ListQuery(limit=10, owners=True))
    row = next(row for row in named["conversations"] if row["user_id"] == "bob")

    assert "user_name" not in row


def test_a_project_with_no_directory_still_lists_its_conversations(db) -> None:
    """No sign-in extension installed, so there is no table to join. The listing is still the answer
    to what was asked; it simply names nobody."""
    named = reads.list_conversations(db, reads.ListQuery(limit=10, owners=True))

    assert named["total"] == 4
    assert all("user_name" not in row for row in named["conversations"])


def test_the_transcript_names_its_owner_on_the_same_terms(db) -> None:
    """A field the index carries and the transcript withholds is the same leak wearing one more
    click — and a name on one screen and an id on the other is a person an operator cannot follow
    between them."""
    _with_directory(db)

    withheld = reads.read_conversation(db, TENANT, "c1")
    assert withheld is not None and "user_name" not in withheld

    named = reads.read_conversation(db, TENANT, "c1", owners=True)
    assert named is not None and named["user_name"] == "Ada Lovelace"


# --- an application that withholds conversation content (ADR 0231) -------------------------------

#: The routes that serve content — every other route of the surface stays.
CONTENT_SCOPES = {routes.SCOPE_CONVERSATIONS, routes.SCOPE_INSPECT}


@pytest.mark.parametrize(("path", "scope"), ROUTES)
def test_a_withholding_host_serves_no_content_even_to_the_launcher(db, launcher, path, scope) -> None:
    app = FastAPI()
    app.include_router(routes.console_reads_router(withhold_conversations=True))
    app.state.db = db
    answer = TestClient(app).get(path, headers=launcher.headers(scope))
    assert answer.status_code == (404 if scope in CONTENT_SCOPES else 200)
