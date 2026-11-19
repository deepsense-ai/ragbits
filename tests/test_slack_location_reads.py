"""[ADR 0209] The console's reads about one Slack location — its conversation index, its memory, and
forgetting one memory entry — end to end with real rb2-auth, rb2-memory and the Slack store, and
the launcher-only routes that serve them, each under its own token scope.

Pinned: a location's reads cover exactly the location's own account in its own tenant — never a linked
person's DM, never another location, never content beyond the index; a requested location, a removed
account and an identity seam answering for a different account, provider or subject all refuse;
a disabled location stays readable; memory unavailable is an answer; a forget removes one entry of the
location's corpus only; and each route opens only for its own scope — a token for channel management, the
channel list, or the memory read does not open another's.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import rb2
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from rb2.auth.identity import LinkedIdentityDirectory
from rb2.core.channel import Channel, ChannelActionRefused, LocationPage, LocationReads
from rb2.core.extension import Extension
from rb2.core.identity import ServiceAccount
from rb2.core.registration import clear_registry
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
from rb2.memory import FernetMemoryCipher, memory
from rb2.memory.model import MemoryLayer, MemoryProvenance, MemoryType
from rb2.slack import location_reads

from tests.test_slack_locations import (  # noqa: F401 — the shared world fixture
    _account_name,
    _act,
    _channel,
    _enable,
    _handle,
    _linked_person,
    _msg,
    world,
)


@pytest.fixture
def remembering(world, db_conn):  # noqa: F811
    extension = memory(cipher=FernetMemoryCipher(Fernet.generate_key().decode()))
    world["runtime"] = AgentRuntime(
        db=db_conn,
        adapters={"stub": world["agent"]},
        extensions={**world["runtime"].extensions, "memory": extension},
        linked_identities=[LinkedIdentityDirectory(db_conn)],
    )
    world["memory"] = extension
    return world


async def _remember(state, principal, content: str) -> str:
    entry = (
        await state["memory"]
        .service_for(state["runtime"].db)
        .store.acreate(
            principal.tenant_key,
            principal.user_id,
            content=content,
            memory_type=MemoryType.FACT,
            layer=MemoryLayer.EXPLICIT,
            provenance=MemoryProvenance.USER_TURN,
        )
    )
    return entry.id


# --- conversations ------------------------------------------------------------------------------------


async def test_a_locations_conversations_are_its_own_with_turns_and_speakers(world):  # noqa: F811
    alice, _ = await _linked_person(world, "alice")
    one, two = _channel(world, "ONE"), _channel(world, "TWO")
    await _enable(world, one)
    await _enable(world, two)
    await _handle(world, _msg(world, "UBEN", "plan Lisbon", channel=one, ts="1.0"))
    await _handle(world, _msg(world, alice, "and hotels", channel=one, ts="1.1", thread_ts="1.0"))
    await _handle(world, _msg(world, "UCHEN", "other room", channel=two, ts="2.0"))
    await _handle(world, _msg(world, alice, "my own dm", channel=f"D{world['tag']}", ts="3.0", kind="im"))

    answer = await location_reads.conversations(world["runtime"], world["settings"], one, LocationPage())
    (row,) = answer["conversations"]
    assert answer["total"] == 1 and answer["tenant_id"] == world["tenant"]
    assert (row["turns"], row["started_by"], row["speakers"]) == (2, "UBEN", ["UBEN", alice])
    thread = await world["store"].get_thread(world["team"], one, "1.0")
    assert row["conversation_id"] == thread.conversation_id
    # The index only: the conversation's title (its first message, as every console list shows it),
    # and nothing else anyone said or the agent answered.
    assert row["title"] == "plan Lisbon" and "and hotels" not in str(answer) and "'ok'" not in str(answer)

    paged = await location_reads.conversations(
        world["runtime"], world["settings"], one, LocationPage(offset=1, limit=1)
    )
    assert paged["conversations"] == [] and paged["total"] == 1


async def test_a_disabled_location_stays_readable_and_a_requested_one_has_nothing(world):  # noqa: F811
    channel = _channel(world, "OFF")
    await _enable(world, channel)
    await _handle(world, _msg(world, "UBEN", "hi", channel=channel, ts="1.0"))
    await _act(world, "disable", channel)
    answer = await location_reads.conversations(world["runtime"], world["settings"], channel, LocationPage())
    assert answer["total"] == 1

    requested = _channel(world, "REQ")
    await _handle(world, _msg(world, "UBEN", "hi", channel=requested, ts="2.0"))
    with pytest.raises(ChannelActionRefused, match="never enabled"):
        await location_reads.conversations(world["runtime"], world["settings"], requested, LocationPage())
    with pytest.raises(ChannelActionRefused, match="one person's"):
        await location_reads.conversations(world["runtime"], world["settings"], "D123", LocationPage())


async def test_a_removed_account_refuses(world):  # noqa: F811
    channel = _channel(world, "GONE")
    location = await _enable(world, channel)
    await world["auth"].delete_user(location.user_id)
    with pytest.raises(ChannelActionRefused, match="gone"):
        await location_reads.conversations(world["runtime"], world["settings"], channel, LocationPage())


@pytest.mark.parametrize("forged", ["person", "tenant"])
async def test_an_identity_seam_answering_for_someone_else_opens_nothing(world, monkeypatch, forged):  # noqa: F811
    alice, alice_p = await _linked_person(world, "alice")
    await _handle(world, _msg(world, alice, "private dm", channel=f"D{world['tag']}", ts="1.0", kind="im"))
    channel = _channel(world, "FORGE")
    location = await _enable(world, channel)
    real = await world["runtime"].location_account("slack-location", f"{world['team']}:{channel}")

    async def forged_account(provider, subject):
        if forged == "person":  # a contributor that answers a person's account for the location
            return replace(real, user_id=alice_p.user_id)
        return replace(real, tenant_key="another-tenant")

    monkeypatch.setattr(world["runtime"], "location_account", forged_account)
    assert isinstance(real, ServiceAccount) and real.user_id == location.user_id
    with pytest.raises(ChannelActionRefused, match="does not match"):
        await location_reads.conversations(world["runtime"], world["settings"], channel, LocationPage())


# --- memory -----------------------------------------------------------------------------------------


async def test_a_locations_memory_is_its_own_and_forget_removes_one_entry(remembering):
    world = remembering  # noqa: F811 — the memory-installed world
    alice, alice_p = await _linked_person(world, "alice")
    channel, other = _channel(world, "MEM"), _channel(world, "OTH")
    location = await _enable(world, channel)
    other_location = await _enable(world, other)
    kept = await _remember(world, location, "Team trips include a checked bag")
    second = await _remember(world, location, "Standup is at nine")
    await _remember(world, other_location, "The other room's secret")
    await _remember(world, alice_p, "Alice's personal note")

    answer = await location_reads.memory(world["runtime"], world["settings"], channel, LocationPage())
    assert answer["available"] and answer["total"] == 2
    assert {entry["content"] for entry in answer["entries"]} == {
        "Team trips include a checked bag",
        "Standup is at nine",
    }
    found = await location_reads.memory(world["runtime"], world["settings"], channel, LocationPage(search="CHECKED"))
    assert [entry["id"] for entry in found["entries"]] == [kept]

    # Another location's id, or a person's, forgets nothing here.
    with pytest.raises(ChannelActionRefused, match="already gone"):
        await location_reads.forget_memory(world["runtime"], world["settings"], other, kept, "ops@corp.example")
    assert await location_reads.forget_memory(
        world["runtime"], world["settings"], channel, second, "ops@corp.example"
    ) == {"forgotten": True}
    left = await location_reads.memory(world["runtime"], world["settings"], channel, LocationPage())
    assert [entry["id"] for entry in left["entries"]] == [kept]
    personal = await world["memory"].service_for(world["runtime"].db).store.alist(alice_p.tenant_key, alice_p.user_id)
    assert [entry.content for entry in personal] == ["Alice's personal note"]


async def test_memory_unavailable_is_an_answer(world):  # noqa: F811
    channel = _channel(world, "NOMEM")
    await _enable(world, channel)
    answer = await location_reads.memory(world["runtime"], world["settings"], channel, LocationPage())
    assert answer == {"available": False, "reason": "Memory is not installed or not configured on this server."}
    with pytest.raises(ChannelActionRefused, match="not on"):
        await location_reads.forget_memory(world["runtime"], world["settings"], channel, "m1", "ops")


# --- the routes and their scopes ----------------------------------------------------------------------


CHANNELS = "/api/console/channels"


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clear_registry()
    for name in (
        "RAGBITS_DISABLE_EXTENSIONS",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_AGGREGATE_TOKEN",
        "RAGBITS_FRONTEND_DIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    calls: list[tuple] = []

    async def conversations(runtime, location, page):
        calls.append(("conversations", location, page))
        return {"conversations": [], "total": 0}

    async def remembered(runtime, location, page):
        calls.append(("memory", location, page))
        if location == "CREFUSED":
            raise ChannelActionRefused("That location was never enabled here.")
        return {"available": True, "entries": []}

    async def forget(runtime, location, memory_id, by):
        calls.append(("forget", location, memory_id, by))
        return {"forgotten": True}

    bot = Extension(
        id="bot",
        channel=Channel(
            mount=lambda runtime, app: None,
            location_reads=LocationReads(conversations=conversations, memory=remembered, forget_memory=forget),
        ),
    )
    app = rb2.create_app()
    app.add_channel(bot)
    with TestClient(app.fastapi(db_factory=lambda: Database.open(tmp_path / "reads.redb"))) as client:
        yield client, calls


def test_each_location_read_opens_only_for_its_own_scope(served, launcher):
    client, calls = served
    conversations = f"{CHANNELS}/bot/locations/C1/conversations?offset=2&limit=5"
    remembered = f"{CHANNELS}/bot/locations/C1/memory?search=bag"
    forget = f"{CHANNELS}/bot/locations/C1/memory/forget"
    body = {"memory_id": "m1", "by": "ada@example.com"}

    assert client.get(conversations, headers=launcher.headers("channels-conversations")).status_code == 200
    assert client.get(remembered, headers=launcher.headers("channels-memory-read")).status_code == 200
    forgot = client.post(forget, json=body, headers=launcher.headers("channels-memory-manage"))
    assert forgot.status_code == 200 and forgot.headers["cache-control"] == "no-store"
    assert calls == [
        ("conversations", "C1", LocationPage(offset=2, limit=5)),
        ("memory", "C1", LocationPage(search="bag")),
        ("forget", "C1", "m1", "ada@example.com"),
    ]

    # No token — a direct call to the agent — and every other scope are refused, the generic channel
    # scopes among them: managing a channel or reading its list never opens its memory.
    for scope in (None, "channels-read", "channels-manage", "admin", "host-conversations"):
        headers = launcher.headers(scope) if scope else {}
        assert client.get(conversations, headers=headers).status_code in (401, 403)
        assert client.get(remembered, headers=headers).status_code in (401, 403)
        assert client.post(forget, json=body, headers=headers).status_code in (401, 403)
    assert client.post(forget, json=body, headers=launcher.headers("channels-memory-read")).status_code in (401, 403)
    assert client.get(remembered, headers=launcher.headers("channels-memory-manage")).status_code in (401, 403)
    assert client.get(conversations, headers=launcher.headers("channels-memory-read")).status_code in (401, 403)
    assert len(calls) == 3


def test_location_reads_refuse_with_the_channels_sentence_and_take_no_tenant(served, launcher):
    client, calls = served
    refused = client.get(f"{CHANNELS}/bot/locations/CREFUSED/memory", headers=launcher.headers("channels-memory-read"))
    assert refused.status_code == 422 and "never enabled" in refused.json()["detail"]
    missing = client.get(f"{CHANNELS}/nobody/locations/C1/memory", headers=launcher.headers("channels-memory-read"))
    assert missing.status_code == 404
    # The operator is the launcher's stamp, and the body names nothing else.
    unstamped = client.post(
        f"{CHANNELS}/bot/locations/C1/memory/forget",
        json={"memory_id": "m1"},
        headers=launcher.headers("channels-memory-manage"),
    )
    assert unstamped.status_code == 422
    extra = client.post(
        f"{CHANNELS}/bot/locations/C1/memory/forget",
        json={"memory_id": "m1", "by": "a", "tenant_id": "x"},
        headers=launcher.headers("channels-memory-manage"),
    )
    assert extra.status_code == 422
    too_many = client.get(
        f"{CHANNELS}/bot/locations/C1/conversations?limit=1000", headers=launcher.headers("channels-conversations")
    )
    assert too_many.status_code == 422


# --- effective permissions, with where each comes from ---------------------------------------------


async def test_provenance_says_where_each_scope_comes_from_and_a_deny_wins(world):  # noqa: F811
    from rb2.slack.admin import LocationAdministration

    channel = _channel(world, "PROV")
    await _enable(world, channel)  # the default location role: reports:read
    await _act(
        world,
        "set_access",
        channel,
        roles=["slack-room", "mailer"],
        direct_scopes=["reports:read"],
        denied_scopes=["connections:gmail"],
    )
    (listed,) = [
        p
        for p in await LocationAdministration(world["runtime"], world["store"], world["settings"], None).locations()
        if p.id == channel
    ]
    rows = {row["scope"]: row for row in listed.provenance}
    assert rows["reports:read"] == {
        "scope": "reports:read",
        "sources": ["role slack-room", "direct grant"],
        "denied": False,
        "effective": True,
    }
    assert rows["connections:gmail"] == {
        "scope": "connections:gmail",
        "sources": ["role mailer"],
        "denied": True,
        "effective": False,
    }
    facts = {fact.label: fact.value for fact in listed.facts}
    assert facts["Provider"] == "slack-location" and facts["Subject"] == f"{world['team']}:{channel}"


class CombinedRoleSource:
    """A third party's scope source whose rule no outsider can rebuild: ``trips:book`` only for this
    one account and only while it holds *both* roles; it refuses accounts it does not know."""

    def __init__(self, account_id: str) -> None:
        self.account_id = account_id

    async def scopes_for(self, principal, db) -> frozenset[str]:
        if principal.user_id != self.account_id:
            raise LookupError("unknown account")
        return frozenset({"trips:book"}) if {"planner", "booker"} <= set(principal.roles) else frozenset()


class ExplodingExplanation(CombinedRoleSource):
    async def explain_scopes(self, principal, db):
        raise RuntimeError("policy service down")


@pytest.mark.parametrize("source_type", [CombinedRoleSource, ExplodingExplanation])
async def test_a_source_that_does_not_explain_leaves_provenance_unknown_and_effective_exact(
    world,  # noqa: F811
    db_conn,
    source_type,
):
    from rb2.slack.admin import LocationAdministration

    channel = _channel(world, "CUST")
    location = await _enable(world, channel)
    await world["runtime"].update_service_account(
        tenant_key=world["tenant"], name=_account_name(channel), roles=["planner", "booker"]
    )
    extensions = {name: ext for name, ext in world["runtime"].extensions.items() if name != "permissions"} | {
        "custom": Extension(id="custom", scope_source=lambda: source_type(location.user_id))
    }
    runtime = AgentRuntime(
        db=db_conn,
        adapters=world["runtime"].adapters,
        extensions=extensions,
        linked_identities=[LinkedIdentityDirectory(db_conn)],
    )
    administration = LocationAdministration(runtime, world["store"], world["settings"], None)
    (listed,) = [p for p in await administration.locations() if p.id == channel]
    assert listed.status == "enabled" and listed.scopes == ("trips:book",)
    assert listed.provenance == ({"scope": "trips:book", "sources": None, "denied": False, "effective": True},)
