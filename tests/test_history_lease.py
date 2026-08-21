"""The conversation lease of @nb/adr/0032 (:mod:`rb2.history.lease`): take, cache, renew,
contest, give up, release.

The aggregate is an ``httpx.MockTransport`` scripted per test, swapped in under the
``AggregateClient`` (the client itself is drain.py's concern); the clock is a fake the module
reads through, so TTL boundaries are asserted exactly rather than slept through.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from rb2.history import lease as lease_mod
from rb2.history.drain import AggregateClient, AggregateUnavailable
from rb2.history.lease import (
    CONTEST_GIVE_UP_S,
    DEFAULT_LEASE_TTL_S,
    PRE_LEASE_GENERATION,
    ConversationLeases,
    Lease,
    NoLeases,
)

TENANT = "t-lease"
CONV = "conv-1"
ME = "instance-a"
OTHER = "instance-b"


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeAggregate:
    """Scripted ``POST``/``DELETE /leases``; records every request body it saw."""

    def __init__(self) -> None:
        self.acquires: list[dict] = []
        self.releases: list[dict] = []
        self.responses: list[httpx.Response] = []
        self.release_status = 204

    def grant(self, generation: int, until: float) -> None:
        self.responses.append(
            httpx.Response(200, json={"granted": True, "lease_generation": generation, "lease_until": until})
        )

    def refuse(self, owner: str = OTHER, until: float = 0.0) -> None:
        self.responses.append(
            httpx.Response(409, json={"granted": False, "owner_instance": owner, "lease_until": until})
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/ragbits/aggregate/leases")
        assert request.headers["Authorization"] == "Bearer tok"
        body = json.loads(request.content)
        if request.method == "POST":
            self.acquires.append(body)
            assert self.responses, "unexpected acquire"
            return self.responses.pop(0)
        assert request.method == "DELETE"
        self.releases.append(body)
        return httpx.Response(self.release_status)


@pytest.fixture
def clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(lease_mod, "time", clock)
    return clock


@pytest.fixture
async def aggregate():
    return FakeAggregate()


@pytest.fixture
async def client(aggregate):
    client = AggregateClient("http://launcher", "tok")
    await client._http.aclose()
    client._http = httpx.AsyncClient(
        base_url="http://launcher/ragbits/aggregate",
        headers={"Authorization": "Bearer tok"},
        transport=httpx.MockTransport(aggregate.handler),
    )
    yield client
    await client.aclose()


@pytest.fixture
def leases(client):
    return ConversationLeases(client, ME)


# --- Lease.needs_renewal: the pure TTL boundary -------------------------------------------------


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (60.0, False),  # exactly half the TTL left: not yet
        (60.001, False),  # just above
        (59.999, True),  # just below
        (0.0, True),
        (-5.0, True),  # already lapsed
    ],
)
def test_needs_renewal_at_half_ttl(remaining, expected):
    lease = Lease(generation=3, until=1000.0 + remaining)
    assert lease.needs_renewal(120, 1000.0) is expected


# --- NoLeases -------------------------------------------------------------------------------------


async def test_no_leases_is_always_pre_lease():
    none = NoLeases()
    assert await none.generation_for(TENANT, CONV) == PRE_LEASE_GENERATION
    assert await none.generation_for(TENANT, None) == PRE_LEASE_GENERATION
    assert await none.release_all() is None


# --- ConversationLeases ----------------------------------------------------------------------------


def test_init_defaults(client):
    keeper = ConversationLeases(client, ME)
    assert keeper.client is client
    assert keeper.instance_id == ME
    assert keeper.ttl_s == DEFAULT_LEASE_TTL_S
    assert ConversationLeases(client, ME, ttl_s=7).ttl_s == 7


async def test_conversation_less_envelope_never_touches_the_aggregate(leases, aggregate):
    assert await leases.generation_for(TENANT, None) == PRE_LEASE_GENERATION
    assert aggregate.acquires == []


async def test_acquire_then_cache_hit(leases, aggregate, clock):
    aggregate.grant(5, clock.now + DEFAULT_LEASE_TTL_S)
    assert await leases.generation_for(TENANT, CONV) == 5
    assert aggregate.acquires == [{"tenant": TENANT, "conversation_id": CONV, "instance_id": ME, "ttl_s": 120}]
    # Well inside the first half of the TTL: served from the cache, no second request.
    clock.advance(30)
    assert await leases.generation_for(TENANT, CONV) == 5
    assert len(aggregate.acquires) == 1


async def test_renews_once_less_than_half_ttl_remains(leases, aggregate, clock):
    aggregate.grant(5, clock.now + 120)
    await leases.generation_for(TENANT, CONV)
    clock.advance(60)  # exactly half left — still cached
    assert await leases.generation_for(TENANT, CONV) == 5
    assert len(aggregate.acquires) == 1
    clock.advance(1)  # under half — renewed under the same generation
    aggregate.grant(5, clock.now + 120)
    assert await leases.generation_for(TENANT, CONV) == 5
    assert len(aggregate.acquires) == 2
    assert leases._held[(TENANT, CONV)].until == clock.now + 120


async def test_reacquisition_after_lapse_advances_the_generation(leases, aggregate, clock, caplog):
    aggregate.grant(5, clock.now + 120)
    await leases.generation_for(TENANT, CONV)
    clock.advance(500)  # lapsed entirely; someone else may have held it meanwhile
    aggregate.grant(7, clock.now + 120)
    with caplog.at_level(logging.INFO, logger="rb2.history.lease"):
        assert await leases.generation_for(TENANT, CONV) == 7
    assert leases._held[(TENANT, CONV)].generation == 7
    assert "taken over at generation 7" in caplog.text


async def test_contested_conversation_waits_and_drops_the_stale_generation(leases, aggregate, clock, caplog):
    aggregate.grant(5, clock.now + 120)
    assert await leases.generation_for(TENANT, CONV) == 5
    clock.advance(100)
    aggregate.refuse(OTHER, until=clock.now + 90)
    with caplog.at_level(logging.INFO, logger="rb2.history.lease"):
        assert await leases.generation_for(TENANT, CONV) is None
    # The stale generation is not kept: nothing cached, the contest remembers it for the fence.
    assert (TENANT, CONV) not in leases._held
    contest = leases._contested[(TENANT, CONV)]
    assert (contest.owner, contest.since, contest.last_held) == (OTHER, clock.now, 5)
    assert f"held by {OTHER}" in caplog.text
    # A second refusal while waiting keeps the same contest and does not log again.
    caplog.clear()
    clock.advance(10)
    aggregate.refuse(OTHER)
    with caplog.at_level(logging.INFO, logger="rb2.history.lease"):
        assert await leases.generation_for(TENANT, CONV) is None
    assert leases._contested[(TENANT, CONV)] is contest
    assert caplog.text == ""


async def test_takeover_after_the_owner_lapses(leases, aggregate, clock, caplog):
    aggregate.refuse(OTHER)
    assert await leases.generation_for(TENANT, CONV) is None
    assert leases._contested[(TENANT, CONV)].last_held == PRE_LEASE_GENERATION
    clock.advance(130)
    aggregate.grant(9, clock.now + 120)
    with caplog.at_level(logging.INFO, logger="rb2.history.lease"):
        assert await leases.generation_for(TENANT, CONV) == 9
    assert (TENANT, CONV) not in leases._contested
    assert "taken over at generation 9" in caplog.text


async def test_contest_given_up_ships_under_the_last_held_generation(leases, aggregate, clock, caplog):
    aggregate.grant(4, clock.now + 120)
    await leases.generation_for(TENANT, CONV)
    clock.advance(100)
    aggregate.refuse(OTHER)
    assert await leases.generation_for(TENANT, CONV) is None
    clock.advance(CONTEST_GIVE_UP_S - 1)
    aggregate.refuse(OTHER)
    assert await leases.generation_for(TENANT, CONV) is None  # not yet
    clock.advance(1)
    aggregate.refuse(OTHER)
    with caplog.at_level(logging.WARNING, logger="rb2.history.lease"):
        assert await leases.generation_for(TENANT, CONV) == 4
    assert "for the aggregate to fence" in caplog.text
    assert "shipping under generation 4" in caplog.text


async def test_contest_given_up_without_ever_holding_is_pre_lease(leases, aggregate, clock):
    aggregate.refuse(OTHER)
    assert await leases.generation_for(TENANT, CONV) is None
    clock.advance(CONTEST_GIVE_UP_S)
    aggregate.refuse(owner="")  # an owner the aggregate failed to name
    assert await leases.generation_for(TENANT, CONV) == PRE_LEASE_GENERATION


async def test_unavailable_aggregate_propagates(leases, aggregate):
    aggregate.responses.append(httpx.Response(503, text="down"))
    with pytest.raises(AggregateUnavailable):
        await leases.generation_for(TENANT, CONV)
    assert leases._held == {} and leases._contested == {}


async def test_release_is_a_noop_for_a_lease_not_held(leases, aggregate):
    await leases.release(TENANT, CONV)
    assert aggregate.releases == []


async def test_release_gives_the_lease_back(leases, aggregate, clock):
    aggregate.grant(2, clock.now + 120)
    await leases.generation_for(TENANT, CONV)
    await leases.release(TENANT, CONV)
    assert aggregate.releases == [{"tenant": TENANT, "conversation_id": CONV, "instance_id": ME}]
    assert leases._held == {}
    # The next envelope re-acquires rather than reusing the released generation.
    aggregate.grant(3, clock.now + 120)
    assert await leases.generation_for(TENANT, CONV) == 3


async def test_release_all_releases_every_held_lease(leases, aggregate, clock):
    aggregate.grant(1, clock.now + 120)
    aggregate.grant(1, clock.now + 120)
    aggregate.refuse(OTHER)
    await leases.generation_for(TENANT, "a")
    await leases.generation_for("t2", "b")
    await leases.generation_for(TENANT, "contested")
    await leases.release_all()
    assert sorted((r["tenant"], r["conversation_id"]) for r in aggregate.releases) == [(TENANT, "a"), ("t2", "b")]
    assert leases._held == {}
    await leases.release_all()  # idempotent
    assert len(aggregate.releases) == 2


async def test_release_all_is_best_effort(leases, aggregate, clock, caplog):
    aggregate.grant(1, clock.now + 120)
    aggregate.grant(1, clock.now + 120)
    await leases.generation_for(TENANT, "a")
    await leases.generation_for(TENANT, "b")
    aggregate.release_status = 500
    with caplog.at_level(logging.WARNING, logger="rb2.history.lease"):
        await leases.release_all()
    assert len(aggregate.releases) == 2  # the first failure did not stop the second
    assert caplog.text.count("could not release lease") == 2
    assert leases._held == {}
