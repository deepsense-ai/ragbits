"""[ADR 0211] Named shared credentials: a connection may declare several shared credentials — a
production key and a sandbox one — of which an operator binds one per location.

Driven through real location turns (the agent calls the connection's tool, rb2-connections resolves
the location's credential). Pinned: a location reaches exactly the credential it chose, another location the
one it chose, and a person's turn the connection's own; a bind must name one of the declared choices
and a single-credential connection takes none (backward compatible); the listing carries labels and
whether each is configured, never a value; switching the choice fences what was observed of the old
one; a choice no longer declared resolves nothing; unbinding keeps every shared credential.
"""

# ruff: noqa: F811 — `locations` and `world` are imported as the fixtures these tests build on

from __future__ import annotations

import pytest
from rb2.connections import SharedCredential, StaticApiKeyResolver, connections
from rb2.core.channel import ChannelActionRefused

from tests.test_slack_location_connections import _record_credentials, locations  # noqa: F401
from tests.test_slack_locations import (  # noqa: F401
    _act,
    _admin,
    _channel,
    _enable,
    _handle,
    _linked_person,
    _msg,
    world,
)

PROD, SANDBOX, PERSON = "RAGBITS_TEST_HB_PROD", "RAGBITS_TEST_HB_SANDBOX", "RAGBITS_TEST_HB_DEFAULT"


class HotelTools:
    def __init__(self, key: str) -> None:
        self.key = key

    async def weather_hotel_key(self) -> str:
        """The hotel key this turn holds."""
        return self.key


@pytest.fixture
def hotels(locations, monkeypatch):
    for name, value in ((PROD, "prod-key"), (SANDBOX, "sandbox-key"), (PERSON, "default-key")):
        monkeypatch.setenv(name, value)
    conns = locations["runtime"].extensions["connections"].source
    conns.add(
        "weather-hotels",
        display_name="Hotelbeds",
        resolver=StaticApiKeyResolver(env_var=PERSON),
        shared_credentials={
            "production": SharedCredential("Hotelbeds · production key", StaticApiKeyResolver(env_var=PROD)),
            "sandbox": SharedCredential("Hotelbeds · sandbox", StaticApiKeyResolver(env_var=SANDBOX)),
        },
    )
    conns.tools("weather-hotels")(HotelTools)
    return locations


@pytest.fixture(autouse=True)
def _record_hotels(world):
    """Teach the agent to call the hotel tool on every turn and keep what it answered."""
    agent = world["agent"]
    original = agent._gen

    async def gen(ctx):
        hotel = None
        for spec in ctx.capabilities.tools:
            if spec.name.endswith("weather_hotel_key"):
                value = await spec.handler()
                hotel = value if isinstance(value, str) and "not connected" not in value else None
        async for event in original(ctx):
            yield event
        agent.turns[-1]["hotel"] = hotel

    agent._gen = gen


async def _held(state, channel: str, ts: str, *, kind: str = "channel") -> str | None:
    """The hotel key one turn in ``channel`` carried, by calling the tool as the agent does."""
    await _handle(state, _msg(state, f"USPEAKER{state['tag']}", "which key?", channel=channel, ts=ts, kind=kind))
    return state["agent"].turns[-1]["hotel"]


async def _listed(state, location) -> dict:
    return {entry["connection"]: entry for entry in await _admin(state).bindings(location)}


async def test_each_location_reaches_the_credential_it_chose_and_a_person_the_default(hotels):
    state = hotels
    one, two = _channel(state, "ONE"), _channel(state, "TWO")
    await _enable(state, one)
    await _enable(state, two)
    await _act(state, "bind_connection", one, connection="weather-hotels", credential="production")
    await _act(state, "bind_connection", two, connection="weather-hotels", credential="sandbox")
    assert await _held(state, one, "1.0") == "prod-key"
    assert await _held(state, two, "2.0") == "sandbox-key"
    alice, _ = await _linked_person(state, "alice")
    await _handle(state, _msg(state, alice, "mine", channel=f"D{state['tag']}", ts="3.0", kind="im"))
    assert state["agent"].turns[-1]["hotel"] == "default-key"


async def test_a_bind_names_a_declared_choice_and_a_single_credential_takes_none(hotels):
    state = hotels
    channel = _channel(state, "REQ")
    await _enable(state, channel)
    with pytest.raises(ChannelActionRefused, match="Choose which Hotelbeds credential"):
        await _act(state, "bind_connection", channel, connection="weather-hotels")
    with pytest.raises(ChannelActionRefused, match="Choose which"):
        await _act(state, "bind_connection", channel, connection="weather-hotels", credential="slack")
    with pytest.raises(ChannelActionRefused, match="nothing to choose"):
        await _act(state, "bind_connection", channel, connection="weather", credential="production")
    assert await _act(state, "bind_connection", channel, connection="weather") == {"bound": "shared"}


async def test_the_listing_names_choices_by_label_and_never_a_value(hotels, monkeypatch):
    state = hotels
    monkeypatch.delenv(SANDBOX)
    channel = _channel(state, "LST")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather-hotels", credential="production")
    hotel = (await _listed(state, location))["weather-hotels"]
    assert hotel["choice"] == "production" and hotel["state"] == "connected"
    assert hotel["choices"] == [
        {"id": "production", "label": "Hotelbeds · production key", "configured": True},
        {"id": "sandbox", "label": "Hotelbeds · sandbox", "configured": False},
    ]
    assert "prod-key" not in str(hotel) and "default-key" not in str(hotel)
    assert hotel["last_event"]["choice"] == "production"
    # The Slack connection is never offered, as a choice or a connection.
    assert "slack" not in await _listed(state, location)


async def test_switching_the_choice_fences_the_old_evidence_and_unbind_keeps_the_keys(hotels):
    state = hotels
    channel = _channel(state, "SW")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather-hotels", credential="production")
    await _held(state, channel, "1.0")
    assert (await _listed(state, location))["weather-hotels"]["last_call"]["outcome"] == "answered"
    await _act(state, "bind_connection", channel, connection="weather-hotels", credential="sandbox")
    switched = (await _listed(state, location))["weather-hotels"]
    assert switched["choice"] == "sandbox" and switched["last_call"] is None
    assert await _held(state, channel, "2.0") == "sandbox-key"

    assert await _act(state, "unbind_connection", channel, connection="weather-hotels") == {"removed": True}
    assert await _held(state, channel, "3.0") is None
    other = _channel(state, "SW2")
    await _enable(state, other)
    await _act(state, "bind_connection", other, connection="weather-hotels", credential="sandbox")
    assert await _held(state, other, "4.0") == "sandbox-key"  # the shared credential is untouched


async def test_a_choice_no_longer_declared_resolves_nothing(hotels):
    state = hotels
    channel = _channel(state, "GONE")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather-hotels", credential="sandbox")
    spec = state["runtime"].extensions["connections"].source._specs["weather-hotels"]
    from dataclasses import replace

    state["runtime"].extensions["connections"].source._specs["weather-hotels"] = replace(
        spec, shared_credentials={"production": spec.shared_credentials["production"]}
    )
    assert await _held(state, channel, "1.0") is None
    assert (await _listed(state, location))["weather-hotels"]["state"] == "not_configured"


def test_named_credentials_are_shared_static_keys_with_labels():
    conns = connections()
    from rb2.connections import OAuth2Resolver
    from rb2.connections.oauth2 import GOOGLE

    oauth = OAuth2Resolver(provider=GOOGLE, scopes=["s"], scope_kind="tenant", client_id="c", client_secret="x")
    with pytest.raises(ValueError, match="shared and non-interactive"):
        conns.add(
            "a",
            display_name="A",
            resolver=StaticApiKeyResolver(env_var="X"),
            shared_credentials={"o": SharedCredential("O", oauth)},
        )
    with pytest.raises(ValueError, match="label"):
        conns.add(
            "b",
            display_name="B",
            resolver=StaticApiKeyResolver(env_var="X"),
            shared_credentials={"o": SharedCredential(" ", StaticApiKeyResolver(env_var="Y"))},
        )
    with pytest.raises(ValueError, match="short ids"):
        conns.add(
            "c",
            display_name="C",
            resolver=StaticApiKeyResolver(env_var="X"),
            shared_credentials={"Bad Id": SharedCredential("L", StaticApiKeyResolver(env_var="Y"))},
        )
    user = OAuth2Resolver(provider=GOOGLE, scopes=["s"], scope_kind="user", client_id="c", client_secret="x")
    with pytest.raises(ValueError, match="need a shared resolver"):
        conns.add(
            "d",
            display_name="D",
            resolver=user,
            shared_credentials={"o": SharedCredential("O", StaticApiKeyResolver(env_var="Y"))},
        )


class VaultResolver:
    """A shared, non-interactive resolver that reaches a vault to resolve — a listing must never."""

    credential_scope = "shared"

    def __init__(self) -> None:
        self.resolved = 0

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        return f"vault:{tenant_id}"

    async def resolve(self, grant, *, store, scope_key, connection_id):
        self.resolved += 1
        if getattr(self, "listing", False):
            raise AssertionError("a console listing resolved a credential")
        return "vault-secret"


async def test_a_listing_never_resolves_and_says_presence_unknown(hotels, monkeypatch):
    state = hotels
    vault = VaultResolver()
    conns = state["runtime"].extensions["connections"].source
    conns.add(
        "weather-vault",
        display_name="Vault",
        resolver=StaticApiKeyResolver(env_var=PERSON),
        shared_credentials={"team": SharedCredential("Vault · team secret", vault)},
    )
    channel = _channel(state, "VLT")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather-vault", credential="team")
    vault.listing = True
    listed = (await _listed(state, location))["weather-vault"]
    assert vault.resolved == 0
    assert listed["available"] is None and listed["state"] == "unknown" and not listed["effective"]
    assert listed["choices"] == [{"id": "team", "label": "Vault · team secret", "configured": None}]
    # A static key says passively; the default one is never asked for a location bound to a choice.
    hotel = (await _listed(state, location))["weather-hotels"]
    assert [choice["configured"] for choice in hotel["choices"]] == [True, True]
