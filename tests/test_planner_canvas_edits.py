"""The planner's canvas edits: the person edits a plan beside the model filling it.

The home conversation fills sections with ``record_findings``; the person edits the plan's title,
goal and summary and every section's title, brief and content on the canvas, adds and removes
sections. An edit carries the revision the canvas read and is refused (409) when the plan moved on,
and ``edited_by`` tells the model which content is the person's own words.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rb2.core.principal import Principal
from rb2.serve.identity import get_principal
from rb2.serve.identity import get_principal
from rb2.planner.capability import PlannerTools, _render_home, _Scope
from rb2.planner.model import WorkstreamDraft, render_overview, workstream
from rb2.planner.router import router
from rb2.planner.store import EXTENSION_ID, SCHEMA, PlanStore, StaleRevision, link_of

TENANT, USER = "t1", "u1"


@pytest.fixture
def db(storage_db):
    apply_schemas(storage_db, {EXTENSION_ID: SCHEMA})
    return storage_db


@pytest.fixture
def store(db):
    return PlanStore(db, TENANT, USER)


async def _plan(store: PlanStore) -> dict:
    drafts = [WorkstreamDraft(title="Flights", brief="WAW to Tokyo"), WorkstreamDraft(title="Stays", brief="Tokyo")]
    return await store.create("home-1", "Japan", "Two weeks", drafts, frozenset())


async def test_a_stale_revision_is_refused_and_changes_nothing(store):
    plan = await _plan(store)
    flights = plan["workstreams"][0]["id"]
    moved = await store.edit_workstream(plan["plan_id"], flights, findings="LOT direct", edited_by="assistant")
    with pytest.raises(StaleRevision):
        await store.edit_workstream(
            plan["plan_id"], flights, expected_revision=plan["revision"], findings="mine", edited_by="user"
        )
    after = await store.plan(plan["plan_id"])
    assert after["revision"] == moved["revision"]
    assert workstream(after, flights)["findings"] == "LOT direct"


async def test_edited_by_follows_the_content_only(store):
    plan = await _plan(store)
    flights = plan["workstreams"][0]["id"]
    row = await store.edit_workstream(plan["plan_id"], flights, findings="Fly LOT", edited_by="user")
    assert workstream(row, flights)["edited_by"] == "user"
    # Retitling is not rewriting the content: who wrote it stays.
    row = await store.edit_workstream(plan["plan_id"], flights, title="Flights (LOT)", edited_by="assistant")
    assert workstream(row, flights)["edited_by"] == "user"


async def test_removing_a_section_unbinds_its_deep_dive(store, db):
    plan = await _plan(store)
    flights = plan["workstreams"][0]["id"]
    assert await store.bind("dive-1", flights)
    row = await store.remove_workstream(plan["plan_id"], flights)
    assert [w["title"] for w in row["workstreams"]] == ["Stays"]
    assert await db.aread(lambda view: link_of(view, TENANT, "dive-1")) is None
    assert await store.for_workstream(flights) is None


async def test_the_home_sees_every_section_in_full_and_whose_words_they_are(store):
    plan = await _plan(store)
    flights, stays = (w["id"] for w in plan["workstreams"])
    long_stay = "Shinjuku. " * 50  # past the overview's old 400-character taste
    await store.edit_workstream(plan["plan_id"], flights, findings="- LOT direct\n- 2 adults", edited_by="user")
    row = await store.edit_workstream(plan["plan_id"], stays, findings=long_stay, edited_by="assistant")
    home = _render_home(row)
    assert "- LOT direct\n" in home and "written by the user" in home
    assert long_stay.strip() in home
    assert "Deep dive" in home
    # Elsewhere the overview still clips, and says so.
    assert "clipped" in render_overview(row, findings_chars=100)


async def test_the_model_writing_a_section_marks_it_as_its_own(store):
    plan = await _plan(store)
    flights = plan["workstreams"][0]["id"]
    tools = PlannerTools(_Scope(store=store, conversation_id="home-1", specialists={}, plan_id=plan["plan_id"]))
    assert "updated" in await tools.record_findings("LOT direct, 2 adults", workstream_id=flights)
    row = await store.plan(plan["plan_id"])
    assert workstream(row, flights)["edited_by"] == "assistant"


@pytest.fixture
def client(db):
    app = FastAPI()
    app.state.db = db
    app.include_router(router({}))
    app.dependency_overrides[get_principal] = lambda: Principal(user_id=USER, tenant_key=TENANT)
    return TestClient(app)


async def test_the_canvas_edits_a_section_and_the_plan(client, store):
    plan = await _plan(store)
    flights = plan["workstreams"][0]["id"]
    base = f"/api/planner/plans/{plan['plan_id']}"

    answer = client.patch(f"{base}/workstreams/{flights}", json={"revision": plan["revision"], "findings": " Fly LOT "})
    assert answer.status_code == 200
    edited = answer.json()["plan"]
    section = next(w for w in edited["workstreams"] if w["id"] == flights)
    assert (section["findings"], section["edited_by"]) == ("Fly LOT", "user")

    answer = client.patch(base, json={"revision": edited["revision"], "summary": "Book LOT", "title": "Japan 2027"})
    assert answer.status_code == 200
    assert answer.json()["plan"]["summary_edited_by"] == "user"
    assert answer.json()["plan"]["title"] == "Japan 2027"

    # The canvas still holds the first revision: refused, not overwritten.
    stale = client.patch(f"{base}/workstreams/{flights}", json={"revision": plan["revision"], "findings": "old"})
    assert stale.status_code == 409


async def test_the_canvas_adds_and_removes_sections(client, store):
    plan = await _plan(store)
    base = f"/api/planner/plans/{plan['plan_id']}"
    added = client.post(f"{base}/workstreams", json={"revision": plan["revision"], "title": "Food", "brief": "Ramen"})
    assert added.status_code == 200
    after = added.json()["plan"]
    food = after["workstreams"][-1]
    assert (food["title"], food["brief"], food["findings"]) == ("Food", "Ramen", "")

    removed = client.post(f"{base}/workstreams/{food['id']}/remove", json={"revision": after["revision"]})
    assert removed.status_code == 200
    assert [w["title"] for w in removed.json()["plan"]["workstreams"]] == ["Flights", "Stays"]


async def test_someone_elses_plan_is_not_found(client, db):
    other = PlanStore(db, TENANT, "someone-else")
    plan = await _plan(other)
    answer = client.patch(f"/api/planner/plans/{plan['plan_id']}", json={"revision": plan["revision"], "goal": "x"})
    assert answer.status_code == 404


async def test_a_plan_starts_with_what_the_conversation_already_settled(store):
    drafts = [
        WorkstreamDraft(title="Flights", brief="KRK to LIS", content="- From Kraków, no points"),
        WorkstreamDraft(title="Stays", brief="Lisbon"),
    ]
    plan = await store.create("home-2", "Portugal", "Ten days", drafts, frozenset())
    flights, stays = plan["workstreams"]
    assert (flights["findings"], flights["edited_by"]) == ("- From Kraków, no points", "assistant")
    assert (stays["findings"], stays["edited_by"]) == ("", None)
