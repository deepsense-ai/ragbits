"""The breakdown canvas's edits: the person edits a breakdown beside the model filling it.

The home conversation fills sections with ``write_section``; the person edits the breakdown's title,
goal and summary and every section's title, brief and content on the canvas, adds and removes
sections. An edit carries the revision the canvas read and is refused (409) when the breakdown moved
on, and ``edited_by`` tells the model which content is the person's own words.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rb2.breakdown.capability import BreakdownTools, _render_home, _Scope
from rb2.breakdown.model import Catalog, SectionDraft, render_overview, section
from rb2.breakdown.router import router
from rb2.breakdown.store import EXTENSION_ID, SCHEMA, BreakdownStore, StaleRevision, link_of
from rb2.core.principal import Principal
from rb2.db import apply_schemas
from rb2.serve.identity import get_principal

TENANT, USER = "t1", "u1"
CATALOG = Catalog()


@pytest.fixture
def db(storage_db):
    apply_schemas(storage_db, {EXTENSION_ID: SCHEMA})
    return storage_db


@pytest.fixture
def store(db):
    return BreakdownStore(db, TENANT, USER, CATALOG)


async def _plan(store: BreakdownStore) -> dict:
    drafts = [SectionDraft(title="Flights", brief="WAW to Tokyo"), SectionDraft(title="Stays", brief="Tokyo")]
    return await store.create("home-1", "Japan", "Two weeks", drafts)


async def test_a_stale_revision_is_refused_and_changes_nothing(store):
    plan = await _plan(store)
    flights = plan["sections"][0]["id"]
    moved = await store.edit_section(plan["breakdown_id"], flights, content="LOT direct", edited_by="assistant")
    with pytest.raises(StaleRevision):
        await store.edit_section(
            plan["breakdown_id"], flights, expected_revision=plan["revision"], content="mine", edited_by="user"
        )
    after = await store.breakdown(plan["breakdown_id"])
    assert after["revision"] == moved["revision"]
    assert section(after, flights)["content"] == "LOT direct"


async def test_edited_by_follows_the_content_only(store):
    plan = await _plan(store)
    flights = plan["sections"][0]["id"]
    row = await store.edit_section(plan["breakdown_id"], flights, content="Fly LOT", edited_by="user")
    assert section(row, flights)["edited_by"] == "user"
    # Retitling is not rewriting the content: who wrote it stays.
    row = await store.edit_section(plan["breakdown_id"], flights, title="Flights (LOT)", edited_by="assistant")
    assert section(row, flights)["edited_by"] == "user"


async def test_removing_a_section_unbinds_its_deep_dive(store, db):
    plan = await _plan(store)
    flights = plan["sections"][0]["id"]
    assert await store.bind("dive-1", flights)
    row = await store.remove_section(plan["breakdown_id"], flights)
    assert [w["title"] for w in row["sections"]] == ["Stays"]
    assert await db.aread(lambda view: link_of(view, TENANT, "dive-1")) is None
    assert await store.for_section(flights) is None


async def test_the_home_sees_every_section_in_full_and_whose_words_they_are(store):
    plan = await _plan(store)
    flights, stays = (w["id"] for w in plan["sections"])
    long_stay = "Shinjuku. " * 50  # past the overview's old 400-character taste
    await store.edit_section(plan["breakdown_id"], flights, content="- LOT direct\n- 2 adults", edited_by="user")
    row = await store.edit_section(plan["breakdown_id"], stays, content=long_stay, edited_by="assistant")
    home = _render_home((row, CATALOG, False))
    assert "- LOT direct\n" in home and "written by the user" in home
    assert long_stay.strip() in home
    assert "Deep dive" in home
    # Elsewhere the overview still clips, and says so.
    assert "clipped" in render_overview(row, CATALOG, content_chars=100)


async def test_the_model_writing_a_section_marks_it_as_its_own(store):
    plan = await _plan(store)
    flights = plan["sections"][0]["id"]
    tools = BreakdownTools(
        _Scope(store=store, conversation_id="home-1", catalog=CATALOG, breakdown_id=plan["breakdown_id"])
    )
    assert "updated" in await tools.write_section(flights, content="LOT direct, 2 adults")
    row = await store.breakdown(plan["breakdown_id"])
    assert section(row, flights)["edited_by"] == "assistant"


@pytest.fixture
def client(db):
    app = FastAPI()
    app.state.db = db
    app.include_router(router(CATALOG))
    app.dependency_overrides[get_principal] = lambda: Principal(user_id=USER, tenant_key=TENANT)
    return TestClient(app)


async def test_the_canvas_edits_a_section_and_the_breakdown(client, store):
    plan = await _plan(store)
    flights = plan["sections"][0]["id"]
    base = f"/api/breakdown/breakdowns/{plan['breakdown_id']}"

    answer = client.patch(f"{base}/sections/{flights}", json={"revision": plan["revision"], "content": " Fly LOT "})
    assert answer.status_code == 200
    edited = answer.json()["breakdown"]
    item = next(w for w in edited["sections"] if w["id"] == flights)
    assert (item["content"], item["edited_by"]) == ("Fly LOT", "user")

    answer = client.patch(base, json={"revision": edited["revision"], "summary": "Book LOT", "title": "Japan 2027"})
    assert answer.status_code == 200
    assert answer.json()["breakdown"]["summary_edited_by"] == "user"
    assert answer.json()["breakdown"]["title"] == "Japan 2027"

    # The canvas still holds the first revision: refused, not overwritten.
    stale = client.patch(f"{base}/sections/{flights}", json={"revision": plan["revision"], "content": "old"})
    assert stale.status_code == 409


async def test_the_canvas_adds_and_removes_sections(client, store):
    plan = await _plan(store)
    base = f"/api/breakdown/breakdowns/{plan['breakdown_id']}"
    added = client.post(f"{base}/sections", json={"revision": plan["revision"], "title": "Food", "brief": "Ramen"})
    assert added.status_code == 200
    after = added.json()["breakdown"]
    food = after["sections"][-1]
    assert (food["title"], food["brief"], food["content"]) == ("Food", "Ramen", "")

    removed = client.post(f"{base}/sections/{food['id']}/remove", json={"revision": after["revision"]})
    assert removed.status_code == 200
    assert [w["title"] for w in removed.json()["breakdown"]["sections"]] == ["Flights", "Stays"]


async def test_someone_elses_breakdown_is_not_found(client, db):
    other = BreakdownStore(db, TENANT, "someone-else", CATALOG)
    plan = await _plan(other)
    answer = client.patch(
        f"/api/breakdown/breakdowns/{plan['breakdown_id']}", json={"revision": plan["revision"], "goal": "x"}
    )
    assert answer.status_code == 404


async def test_a_breakdown_starts_with_what_the_conversation_already_settled(store):
    drafts = [
        SectionDraft(title="Flights", brief="KRK to LIS", content="- From Kraków, no points"),
        SectionDraft(title="Stays", brief="Lisbon"),
    ]
    plan = await store.create("home-2", "Portugal", "Ten days", drafts)
    flights, stays = plan["sections"]
    assert (flights["content"], flights["edited_by"]) == ("- From Kraków, no points", "assistant")
    assert (stays["content"], stays["edited_by"]) == ("", None)


def test_the_breakdown_reads_its_own_commands_off_the_message():
    from rb2.breakdown.capability import CommandCall, parse_command, slash_command
    from rb2.breakdown.model import Template

    assert parse_command("/breakdown trip Japan in April") == CommandCall("breakdown", "trip Japan in April")
    assert parse_command("  /deep-dive ab12cd34\n\nDeep dive: Flights").arguments.startswith("ab12cd34")
    # Only a leading breakdown command counts; anything else is plain text.
    assert parse_command("please /breakdown this") is None
    assert parse_command("/breakdowns") is None
    assert parse_command("/compact") is None
    assert parse_command(None) is None
    # The composer's entry is offered only when the person may start a breakdown.
    assert slash_command(Catalog(free="agent")) is None
    assert slash_command(Catalog(free="user"))["name"] == "breakdown"
    trip = Template(id="trip", title="Trip", description="", invocation="user", sections=())
    hinted = slash_command(Catalog(free=None, templates={"trip": trip}))
    assert hinted["hint"] == "[trip] what to break down"
