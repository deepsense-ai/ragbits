"""Extension writers name the scope of every write (ADR 0033, issue #282).

``HistoryStore`` has always passed ``Context(tenant, conversation)``; the four extensions that own
replicating tables passed nothing, so the change journal was left to guess. It guesses well for a
table whose key leads with ``tenant_id`` (settings, feedback, bugreports) — but never for the
conversation, which reaches the envelope *only* from the context, and not at all for
``connections/grants``, whose key is the resolver's opaque ``scope_key``.

What that costs, and what these tests pin: ``enqueue_erase`` drops a scope's pending outbox rows by
matching the envelope's ``tenant`` and ``conversation_id``, so an unnamed scope leaves queued rows
behind for an erase to miss; and the aggregate resolves a row's scope from the row's own
``tenant``/``tenant_id`` field, so a grant has to carry its tenant in the value as well as on the
envelope to be reachable by a tenant erase.
"""

from __future__ import annotations

import uuid

import pytest
from rb2.bugreports.store import REPORTS, BugReportStore
from rb2.connections.store import GRANTS, ConnectionGrantStore
from rb2.core.schemas import installed_schemas
from rb2.db import Database, apply_schemas
from rb2.feedback import extension as feedback_extension
from rb2.feedback.store import FEEDBACK, FeedbackStore
from rb2.history.replication import enqueue_erase, install, tenant_of
from rb2.history.retention import erase_conversation
from rb2.history.tables import CONVERSATIONS, CORE, REPLICATION_OUTBOX, now_utc
from rb2.settings.store import SETTINGS, SettingsStore


@pytest.fixture()
def installed(tmp_path) -> Database:
    """A private database carrying every installed schema, with the outbox writer installed.

    Private, not the shared session one: building a FastAPI app applies *that app's* schema set to
    whatever database it was handed, so the shared fixture's registered tables are whichever app a
    previous test built last — and an unregistered table is not a replicating one.
    """
    db = Database.open(tmp_path / "write-scope.redb")
    apply_schemas(db, installed_schemas())
    install(db)
    return db


def _seed_conversation(db: Database, tenant: str, conversation_id: str) -> None:
    """A minimal live, owned conversation — the predicate feedback and bugreports check. Written
    unjournaled so the only envelopes in these tests are the extension's own."""
    with db.write_sync(CORE.module_id, replicate=False) as txn:
        txn.put(
            CONVERSATIONS,
            (tenant, conversation_id),
            {"user_id": "user-1", "status": "active", "created_at": now_utc(), "updated_at": now_utc()},
        )


def _envelopes_for(db: Database, table: str) -> list[tuple[int, dict]]:
    """Every queued envelope carrying a row of ``table``, oldest first."""
    with db.read() as view:
        return [
            (key[0], row)
            for key, row in view.prefix(REPLICATION_OUTBOX)
            if any(r["table"] == table for r in row["rows"])
        ]


def _only_envelope_for(db: Database, table: str) -> dict:
    """The one queued envelope carrying a row of ``table``."""
    matches = [row for _, row in _envelopes_for(db, table)]
    assert len(matches) == 1, f"expected one envelope for {table}, got {len(matches)}"
    return matches[0]


def _scope_key() -> str:
    return f"scope-{uuid.uuid4().hex[:8]}"


# --- settings ------------------------------------------------------------------------------


async def test_settings_write_names_its_tenant_and_no_conversation(installed, tenant):
    await SettingsStore(installed).asave(tenant, "user-1", {"tone": "brief"})

    envelope = _only_envelope_for(installed, SETTINGS.full)
    assert envelope["kind"] == "change"
    assert envelope["tenant"] == tenant
    # A settings row is the user's preference, per tenant — never a conversation's content.
    assert envelope["conversation_id"] is None
    assert [(r["table"], r["key"]) for r in envelope["rows"]] == [(SETTINGS.full, [tenant, "user-1"])]


# --- feedback ------------------------------------------------------------------------------


async def test_feedback_upsert_and_delete_name_the_conversation_they_rate(installed, tenant):
    _seed_conversation(installed, tenant, "c-rated")
    store = FeedbackStore(installed)
    await store.aupsert_feedback(
        tenant, "c-rated", "m1", user_id="user-1", rating="up", category=None, comment=None, apply_detail=False
    )
    envelope = _only_envelope_for(installed, FEEDBACK.full)
    assert (envelope["tenant"], envelope["conversation_id"]) == (tenant, "c-rated")

    assert await store.adelete_feedback(tenant, "c-rated", "m1", "user-1") == 1
    deletes = [
        row
        for _, row in _envelopes_for(installed, FEEDBACK.full)
        if any(r["table"] == FEEDBACK.full and r["key"][0] == tenant and r["value"] is None for r in row["rows"])
    ]
    assert len(deletes) == 1
    assert (deletes[0]["tenant"], deletes[0]["conversation_id"]) == (tenant, "c-rated")


async def test_a_conversation_erase_drops_the_ratings_queued_envelope(installed, tenant):
    """The reason the conversation has to be named: ``enqueue_erase`` matches pending rows on it.
    Without it the rating's envelope outlives the erase and ships after it."""
    _seed_conversation(installed, tenant, "c-erased")
    await FeedbackStore(installed).aupsert_feedback(
        tenant, "c-erased", "m1", user_id="user-1", rating="down", category=None, comment=None, apply_detail=False
    )
    assert _envelopes_for(installed, FEEDBACK.full)

    with installed.write_sync(CORE.module_id, replicate=False) as txn:
        enqueue_erase(txn, tenant, "c-erased")

    assert [row for _, row in _envelopes_for(installed, FEEDBACK.full) if row["tenant"] == tenant] == []


# --- bugreports ----------------------------------------------------------------------------


async def test_erase_replaces_queued_feedback_with_only_its_scrubbed_survivor(installed, tenant):
    _seed_conversation(installed, tenant, "c-erased")
    await FeedbackStore(installed).aupsert_feedback(
        tenant,
        "c-erased",
        "m1",
        user_id="user-1",
        rating="down",
        category="incorrect",
        comment="private comment",
        apply_detail=True,
    )
    ext = feedback_extension()
    erase_conversation(installed, tenant, "c-erased", extension_erasers={ext.id: ext.on_erase})

    envelope = _only_envelope_for(installed, FEEDBACK.full)
    assert envelope["kind"] == "erase"
    survivor = next(row["value"] for row in envelope["rows"] if row["table"] == FEEDBACK.full)
    assert survivor["rating"] == "down"
    assert survivor["category"] == "incorrect"
    assert survivor["comment"] is None
    assert survivor["user_id"] is None
    with installed.read() as view:
        assert view.get(FEEDBACK, (tenant, "c-erased", "m1")) == survivor


async def test_bug_report_names_the_conversation_it_is_about(installed, tenant):
    _seed_conversation(installed, tenant, "c-reported")
    report_id = await BugReportStore(installed).ainsert_bug_report(
        tenant, user_id="user-1", kind="bug", description="it invented a number", conversation_id="c-reported"
    )
    assert report_id is not None

    envelope = _only_envelope_for(installed, REPORTS.full)
    assert (envelope["tenant"], envelope["conversation_id"]) == (tenant, "c-reported")


async def test_a_report_about_the_app_names_its_tenant_and_no_conversation(installed, tenant):
    await BugReportStore(installed).ainsert_bug_report(
        tenant, user_id="user-1", kind="idea", description="dark mode, please"
    )
    envelope = _only_envelope_for(installed, REPORTS.full)
    assert (envelope["tenant"], envelope["conversation_id"]) == (tenant, None)


# --- connections ---------------------------------------------------------------------------


async def test_a_grant_names_its_tenant_on_the_envelope_and_in_the_row(installed, tenant):
    scope_key = _scope_key()
    await ConnectionGrantStore(installed, tenant_id=tenant).upsert_grant(
        scope_key=scope_key, connection_id="google-calendar", credential_data={"access_token": "t"}, expires_at=None
    )

    envelope = _only_envelope_for(installed, GRANTS.full)
    assert envelope["tenant"] == tenant
    # A grant outlives every conversation; naming one would put it inside that conversation's erase.
    assert envelope["conversation_id"] is None

    with installed.read() as view:
        row = view.get(GRANTS, (scope_key, "google-calendar"))
    assert row["tenant_id"] == tenant
    # The row carries it because the aggregate's erase resolves a row's scope from the row itself.
    assert tenant_of(installed.specs[GRANTS.full], (scope_key, "google-calendar"), row, None) == tenant


async def test_forgetting_a_grant_names_the_tenant_too(installed, tenant):
    scope_key = _scope_key()
    store = ConnectionGrantStore(installed, tenant_id=tenant)
    await store.upsert_grant(
        scope_key=scope_key, connection_id="google-calendar", credential_data={"access_token": "t"}, expires_at=None
    )
    assert await store.delete_grant(scope_key, "google-calendar") is True

    deletes = [
        row
        for _, row in _envelopes_for(installed, GRANTS.full)
        if any(r["table"] == GRANTS.full and r["key"][0] == scope_key and r["value"] is None for r in row["rows"])
    ]
    assert len(deletes) == 1
    assert deletes[0]["tenant"] == tenant


async def test_a_tenant_erase_drops_the_grants_queued_envelope(installed, tenant):
    scope_key = _scope_key()
    await ConnectionGrantStore(installed, tenant_id=tenant).upsert_grant(
        scope_key=scope_key, connection_id="google-calendar", credential_data={"access_token": "t"}, expires_at=None
    )
    with installed.write_sync(CORE.module_id, replicate=False) as txn:
        enqueue_erase(txn, tenant)

    assert [row for _, row in _envelopes_for(installed, GRANTS.full) if row["tenant"] == tenant] == []


async def test_a_tenant_less_writer_leaves_the_grant_outside_every_tenant(installed):
    """The declared exception (#220 C12): a caller with no tenant writes a grant that no tenant
    erase reaches. It must stay that way, not acquire a guessed tenant. No route reaches this
    today — every one of them has a ``Principal.tenant_key`` — so what is pinned here is the
    store's contract, for a caller that genuinely has none."""
    scope_key = _scope_key()
    await ConnectionGrantStore(installed).upsert_grant(
        scope_key=scope_key, connection_id="google-calendar", credential_data={"access_token": "t"}, expires_at=None
    )

    assert _only_envelope_for(installed, GRANTS.full)["tenant"] is None
    with installed.read() as view:
        assert view.get(GRANTS, (scope_key, "google-calendar"))["tenant_id"] is None


async def test_a_tenant_less_refresh_keeps_the_tenant_the_grant_already_had(installed, tenant):
    """A refresh through a store that has no tenant must not quietly take an existing grant back
    out of every tenant erase."""
    scope_key = _scope_key()
    await ConnectionGrantStore(installed, tenant_id=tenant).upsert_grant(
        scope_key=scope_key, connection_id="google-calendar", credential_data={"access_token": "first"}, expires_at=None
    )
    await ConnectionGrantStore(installed).upsert_grant(
        scope_key=scope_key,
        connection_id="google-calendar",
        credential_data={"access_token": "refreshed"},
        expires_at=None,
    )

    with installed.read() as view:
        assert view.get(GRANTS, (scope_key, "google-calendar"))["tenant_id"] == tenant
