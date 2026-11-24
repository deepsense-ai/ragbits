"""The optional 0-5 conversation rating (ADR 0287, ``contract/insights/v1.md`` §3), driven through
the real routes: the opt-in announcement, owner-only writes, strict bodies, replay, erasure, the
``feedback.conversation_ratings`` dataset, and coexistence with the message thumbs."""

from __future__ import annotations

import contextlib
import json

import pytest
import rb2.shares
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.analytics import analytics
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.insights import conformance
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.store import Permission
from rb2.feedback import erase_conversation as feedback_eraser
from rb2.feedback import feedback
from rb2.feedback.store import CONVERSATION_RATINGS, FEEDBACK
from rb2.feedback.store import erase_tenant as feedback_tenant_eraser
from rb2.history.retention import delete_tenant, erase_conversation
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.shares.store import ConversationShareStore
from rb2.web import WebChannel

from .insights_fixtures import load

_STAMP = MemoryStamp(sdk="stub", version="1")
DATASET = "feedback.conversation_ratings"


class _Stub:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hi")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STAMP)
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


@pytest.fixture(autouse=True)
def _identity(application_launcher):
    return application_launcher


@contextlib.contextmanager
def _app(db_conn, launcher, monkeypatch, **feedback_options):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    heard: list = []

    async def sink(request, principal):
        heard.append(request)

    extensions = resolve_extensions(
        overrides={
            "shares": rb2.shares.shares(allow_reply_grants=True),
            "feedback": feedback(sinks=[sink], **feedback_options),
        }
    )
    app = build_fastapi_app(
        adapters={"stub": _Stub()},
        db=db_conn,
        extensions={**extensions, "analytics": analytics(), "web": WebChannel().extension()},
    )
    with TestClient(app) as client:
        client.heard = heard
        yield client


@pytest.fixture
def client(db_conn, launcher, monkeypatch):
    with _app(db_conn, launcher, monkeypatch, conversation_rating=True) as client:
        yield client


@pytest.fixture
def off_client(db_conn, launcher, monkeypatch):
    with _app(db_conn, launcher, monkeypatch) as client:
        yield client


def _as(user: str, tenant: str) -> dict:
    return signed_user_headers(user, tenant)


def _start(client, conversation_id: str, headers: dict) -> None:
    run = {
        "threadId": conversation_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }
    assert client.post("/agui", json=run, headers=headers).status_code == 200


def _put(client, conversation_id: str, body, headers: dict):
    return client.put(
        f"/api/feedback/conversations/{conversation_id}/rating",
        content=json.dumps(body).encode(),
        headers={**headers, "content-type": "application/json"},
    )


def _delete(client, conversation_id: str, headers: dict):
    return client.delete(f"/api/feedback/conversations/{conversation_id}/rating", headers=headers)


def _replay(client, conversation_id: str, headers: dict) -> dict:
    response = client.get("/api/conversations/replay", params={"conversation_id": conversation_id}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _stored(db_conn, tenant: str) -> dict:
    with db_conn.read() as view:
        return {key[1]: row for key, row in view.prefix(CONVERSATION_RATINGS, tenant)}


def _query(client, launcher, filters=()) -> dict:
    response = client.post(
        f"/api/analytics/datasets/{DATASET}/query",
        json={"filters": list(filters)},
        headers=launcher.headers(SCOPE_ANALYTICS),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _mine(answer: dict, tenant: str) -> list[dict]:
    return [row for row in answer["rows"] if row["tenant_id"] == tenant]


# --- the opt-in ---------------------------------------------------------------------------------


def test_ratings_are_off_by_default_and_refused_server_side(off_client, db_conn, tenant):
    alice = _as("alice", tenant)
    assert (
        off_client.get("/api/config").json()["features"]["feedback"]["conversation_rating"]
        == (load("rating.json")["config"]["disabled"])
    )
    _start(off_client, "c1", alice)

    # Whatever a client shows, the server takes nothing — not even an invalid body gets past the
    # switch to a 422, and a missing conversation is not told apart.
    off = {"detail": "Conversation ratings are not enabled"}
    for response in (
        _put(off_client, "c1", {"rating": 4}, alice),
        _put(off_client, "c1", {"rating": "nope"}, alice),
        _put(off_client, "no-such", {"rating": 4}, alice),
        _delete(off_client, "c1", alice),
    ):
        assert (response.status_code, response.json()) == (404, off)
    assert _stored(db_conn, tenant) == {}
    assert _replay(off_client, "c1", alice)["conversation_rating"] is None
    # The message thumbs are untouched by the switch.
    thumbs = off_client.post(
        "/api/feedback", json={"conversation_id": "c1", "message_id": "m1", "rating": "up"}, headers=alice
    )
    assert thumbs.status_code == 200


def test_enabled_ratings_are_announced(client):
    announced = client.get("/api/config").json()["features"]["feedback"]
    assert announced["conversation_rating"] == load("rating.json")["config"]["enabled"]
    assert announced["like"]["enabled"] is True  # the thumbs' config is unchanged


def test_a_config_override_cannot_announce_what_the_routes_refuse(db_conn, launcher, monkeypatch):
    with _app(db_conn, launcher, monkeypatch, config={"conversation_rating": {"enabled": True}}) as client:
        assert client.get("/api/config").json()["features"]["feedback"]["conversation_rating"] == {"enabled": False}


# --- record, reload, change, clear ---------------------------------------------------------------


def test_record_zero_three_five_reload_change_and_clear(client, db_conn, tenant):
    alice = _as("alice", tenant)
    _start(client, "c1", alice)
    assert _replay(client, "c1", alice)["conversation_rating"] is None  # unrated, not 0

    first_rated_at = None
    for rating in (0, 3, 5):
        response = _put(client, "c1", {"rating": rating}, alice)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"conversation_id", "rating", "rated_at"}
        assert (body["conversation_id"], body["rating"]) == ("c1", rating)
        # A reload shows the rating the owner gave — 0 included.
        replayed = _replay(client, "c1", alice)["conversation_rating"]
        assert replayed == {"rating": rating, "rated_at": body["rated_at"]}
        stored = _stored(db_conn, tenant)["c1"]
        assert stored["rating"] == rating and stored["user_id"] == "alice"
        first_rated_at = first_rated_at or stored["first_rated_at"]
        assert stored["first_rated_at"] == first_rated_at  # a change keeps when it was first given

    cleared = {"conversation_id": "c1", "rating": None, "rated_at": None}
    for _ in range(2):  # idempotent
        response = _delete(client, "c1", alice)
        assert (response.status_code, response.json()) == (200, cleared)
    assert _replay(client, "c1", alice)["conversation_rating"] is None
    assert _stored(db_conn, tenant) == {}


def test_a_conversation_id_with_a_slash_is_addressable(client, tenant):
    alice = _as("alice", tenant)
    _start(client, "team/acme/c1", alice)
    assert _put(client, "team/acme/c1", {"rating": 2}, alice).json()["conversation_id"] == "team/acme/c1"
    assert _replay(client, "team/acme/c1", alice)["conversation_rating"]["rating"] == 2
    assert _delete(client, "team/acme/c1", alice).status_code == 200


@pytest.mark.parametrize("body", load("rating.json")["invalid_bodies"], ids=json.dumps)
def test_invalid_bodies_are_422_and_store_nothing(client, db_conn, tenant, body):
    alice = _as("alice", tenant)
    _start(client, "c1", alice)
    assert _put(client, "c1", body, alice).status_code == 422
    assert _stored(db_conn, tenant) == {}


def test_a_body_that_is_not_json_is_422(client, tenant):
    alice = _as("alice", tenant)
    _start(client, "c1", alice)
    response = client.put(
        "/api/feedback/conversations/c1/rating", content=b"5", headers={**alice, "content-type": "text/plain"}
    )
    assert response.status_code == 422
    assert client.put("/api/feedback/conversations/c1/rating", headers=alice).status_code == 422


# --- owner-only ---------------------------------------------------------------------------------


def test_only_the_owner_rates_or_clears(client, db_conn, tenant, tenant2):
    alice, bob, outsider = _as("alice", tenant), _as("bob", tenant), _as("alice", tenant2)
    _start(client, "c1", alice)
    assert _put(client, "c1", {"rating": 4}, alice).status_code == 200
    missing = {"detail": "Conversation not found"}

    unknown = _put(client, "no-such", {"rating": 4}, alice)
    assert (unknown.status_code, unknown.json()) == (404, missing)
    for headers in (bob, outsider):
        refused = _put(client, "c1", {"rating": 0}, headers)
        assert (refused.status_code, refused.json()) == (404, missing)
        cleared = _delete(client, "c1", headers)
        assert (cleared.status_code, cleared.json()) == (404, missing)
    assert _stored(db_conn, tenant)["c1"]["rating"] == 4  # the owner's rating survived
    assert _stored(db_conn, tenant2) == {}


@pytest.mark.parametrize("permission", [Permission.READ, Permission.WRITE])
def test_a_share_recipient_cannot_rate_and_sees_no_rating(client, db_conn, tenant, permission):
    alice, bob = _as("alice", tenant), _as("bob", tenant)
    _start(client, "c1", alice)
    assert _put(client, "c1", {"rating": 5}, alice).status_code == 200
    ConversationShareStore(db_conn, allow_reply_grants=True).create_share(
        tenant, "c1", "bob", granted_by="alice", permission=permission
    )

    replay = _replay(client, "c1", bob)
    assert replay["owned"] is False
    assert replay["conversation_rating"] == load("rating.json")["replay"]["share_recipient"]["conversation_rating"]
    assert _put(client, "c1", {"rating": 4}, bob).json() == {"detail": "Conversation not found"}
    assert _delete(client, "c1", bob).status_code == 404
    assert _stored(db_conn, tenant)["c1"]["rating"] == 5


# --- coexistence with the thumbs ------------------------------------------------------------------


def test_message_thumbs_and_the_conversation_rating_are_separate_records(client, db_conn, tenant):
    alice = _as("alice", tenant)
    _start(client, "c1", alice)
    thumb = {"conversation_id": "c1", "message_id": "m1", "rating": "down", "category": "incorrect"}
    assert client.post("/api/feedback", json=thumb, headers=alice).status_code == 200
    assert _put(client, "c1", {"rating": 1}, alice).status_code == 200

    replay = _replay(client, "c1", alice)
    assert replay["feedback"] == {"m1": {"rating": "down", "category": "incorrect", "comment": None}}
    assert replay["conversation_rating"]["rating"] == 1

    # Clearing one leaves the other.
    assert _delete(client, "c1", alice).status_code == 200
    assert _replay(client, "c1", alice)["feedback"]["m1"]["rating"] == "down"
    assert _put(client, "c1", {"rating": 2}, alice).status_code == 200
    assert (
        client.delete("/api/feedback", params={"conversation_id": "c1", "message_id": "m1"}, headers=alice).status_code
        == 204
    )
    assert _replay(client, "c1", alice)["conversation_rating"]["rating"] == 2
    with db_conn.read() as view:
        assert view.prefix(FEEDBACK, tenant) == []

    # Sinks hear message thumbs only: an existing sink never receives a conversation rating.
    assert [request.message_id for request in client.heard] == ["m1"]


# --- erasure (ADR 0064) ----------------------------------------------------------------------------


def test_conversation_erase_keeps_a_scrubbed_rating_that_links_nowhere(client, db_conn, launcher, tenant):
    alice = _as("alice", tenant)
    for conversation_id, rating in (("c-kept", 4), ("c-erased", 2)):
        _start(client, conversation_id, alice)
        assert _put(client, conversation_id, {"rating": rating}, alice).status_code == 200

    counts = erase_conversation(db_conn, tenant, "c-erased", extension_erasers={"feedback": feedback_eraser})
    assert counts["conversation_ratings"] == 1

    stored = _stored(db_conn, tenant)["c-erased"]
    assert stored["rating"] == 2 and stored["user_id"] is None  # the number stays, the person goes
    assert _put(client, "c-erased", {"rating": 5}, alice).status_code == 404  # a gravestone takes no rating

    answer = _query(client, launcher)
    [kept] = _mine(answer, tenant)
    assert (kept["conversation_id"], kept["rating"], kept["agent"], kept["retained"]) == ("c-kept", 4, "stub", False)
    retained = [row for row in answer["rows"] if row["retained"]]
    assert any(row["rating"] == 2 for row in retained)
    for row in retained:  # a retained rating names no tenant, conversation or agent
        assert (row["tenant_id"], row["conversation_id"], row["agent"]) == (None, None, None)
    assert not any(row["conversation_id"] == "c-erased" for row in answer["rows"])
    assert answer["metrics"]["rated"] == len(answer["rows"])  # the retained rating still counts


def test_tenant_erase_deletes_every_rating_of_the_tenant(client, db_conn, tenant, tenant2):
    for owner_tenant in (tenant, tenant2):
        headers = _as("alice", owner_tenant)
        _start(client, "c1", headers)
        assert _put(client, "c1", {"rating": 3}, headers).status_code == 200

    counts = delete_tenant(db_conn, tenant, extension_erasers={"feedback": feedback_tenant_eraser})
    assert counts["conversation_ratings"] == 1

    assert _stored(db_conn, tenant) == {}
    assert _stored(db_conn, tenant2)["c1"]["rating"] == 3


# --- the dataset ----------------------------------------------------------------------------------


def test_the_dataset_counts_and_averages_rated_conversations_only(client, launcher, db_conn, tenant):
    alice = _as("alice", tenant)
    for conversation_id in ("c0", "c3", "c5", "c-unrated", "c-cleared"):
        _start(client, conversation_id, alice)
    for conversation_id, rating in (("c0", 0), ("c3", 3), ("c5", 5), ("c-cleared", 1)):
        assert _put(client, conversation_id, {"rating": rating}, alice).status_code == 200
    assert _delete(client, "c-cleared", alice).status_code == 200

    discovered = {
        d["id"]: d
        for d in client.get("/api/analytics/datasets", headers=launcher.headers(SCOPE_ANALYTICS)).json()["datasets"]
    }
    assert DATASET in discovered

    answer = _query(client, launcher)
    mine = _mine(answer, tenant)
    assert sorted(row["rating"] for row in mine) == [0, 3, 5]  # unrated and cleared have no row
    assert all(row["retained"] is False and row["agent"] == "stub" for row in mine)
    metrics = answer["metrics"]
    rows = answer["rows"]
    assert metrics["rated"] == len(rows)
    assert metrics["zero_ratings"] == sum(row["rating"] == 0 for row in rows)
    assert metrics["mean_rating"] == pytest.approx(sum(row["rating"] for row in rows) / len(rows))
    assert metrics["enabled"] == 1
    assert metrics["unrated"] >= 2  # c-unrated and c-cleared at least (the database is shared)
    assert answer["stats"]["complete"] is True

    # Filters the contract declares are honoured; a rating filter cannot speak for the unrated.
    high = _query(client, launcher, [{"column": "rating", "op": "gte", "value": 3}])
    assert sorted(row["rating"] for row in _mine(high, tenant)) == [3, 5]
    assert high["metrics"]["unrated"] is None


def test_the_dataset_reports_ratings_disabled(off_client, launcher):
    assert _query(off_client, launcher)["metrics"]["enabled"] == 0


def test_the_provided_dataset_meets_the_contract():
    from rb2.feedback.analytics import datasets

    [dataset] = datasets()
    assert dataset.id == DATASET
    assert conformance(dataset) == []
