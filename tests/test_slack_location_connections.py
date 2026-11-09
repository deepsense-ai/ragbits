"""[ADR 0202] What a shared location holds, end to end with the shipped resolvers: ``OAuth2Resolver`` per
user and per tenant (its token endpoint faked with respx — nothing else), and ``StaticApiKeyResolver``.

Pinned, each one a regression of the review that found them:

- a tenant-wide grant or a static key reaches a location only where an operator bound it to that location —
  binding location A gives location B nothing, and unbinding B (or A) never deletes the shared credential;
- a per-account credential is the location's own grant, which no other location and no person reaches;
- an unbind revokes atomically: a consent begun before it, finished after, is not kept; a refresh
  running across it does not write the grant back, nor overwrite a grant made after it;
- disabling a location drops its pending consents, keeps what it held, and enabling restores exactly that;
- the turn's tools and :func:`connection_credential` apply the same rule;
- the console's listing says whose credential each is, whether it is bound and whether it is in reach.
"""

# ruff: noqa: F811 — `world` is imported as the fixture these tests build on

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from rb2.connections.oauth2 import GOOGLE, OAuth2Resolver
from rb2.connections.static_key import StaticApiKeyResolver
from rb2.connections.store import OAUTH_STATES, ConnectionGrantStore, GrantRevoked
from rb2.connections.tools import connection_credential
from rb2.core.channel import ChannelActionRefused
from rb2.core.registration import UserContext

from tests.test_slack_locations import (  # noqa: F401 — `world` is the fixture these tests build on
    _act,
    _admin,
    _channel,
    _enable,
    _handle,
    _linked_person,
    _msg,
    world,
)

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
CAL_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
WEATHER_ENV = "RAGBITS_TEST_WEATHER_KEY"


class DriveTools:
    def __init__(self, token: str) -> None:
        self.token = token

    async def drive_token(self) -> str:
        """The Drive token this turn holds."""
        return self.token


class CalendarTools:
    def __init__(self, token: str) -> None:
        self.token = token

    async def calendar_token(self) -> str:
        """The Calendar token this turn holds."""
        return self.token


class WeatherTools:
    def __init__(self, key: str) -> None:
        self.key = key

    async def weather_key(self) -> str:
        """The weather key this turn holds."""
        return self.key


def _oauth(scope: str, kind: str) -> OAuth2Resolver:
    return OAuth2Resolver(provider=GOOGLE, scopes=[scope], scope_kind=kind, client_id="cid", client_secret="secret")


@pytest.fixture
def locations(world, monkeypatch):
    """The locations world with three more connections, unrestricted on purpose: no scope stands in front
    of them, so whatever a location reaches it reaches by binding alone."""
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel")
    monkeypatch.setenv(WEATHER_ENV, "project-weather-key")
    conns = world["runtime"].extensions["connections"].source
    conns.add("drive", display_name="Drive", resolver=_oauth(DRIVE_SCOPE, "tenant"))
    conns.tools("drive")(DriveTools)
    conns.add("calendar", display_name="Calendar", resolver=_oauth(CAL_SCOPE, "user"))
    conns.tools("calendar")(CalendarTools)
    conns.add("weather", display_name="Weather", resolver=StaticApiKeyResolver(env_var=WEATHER_ENV))
    conns.tools("weather")(WeatherTools)
    return world


def _store(world) -> ConnectionGrantStore:
    return ConnectionGrantStore(world["runtime"].db, tenant_id=world["tenant"])


def _key(world, connection_id: str, account_id: str) -> str:
    spec = world["runtime"].extensions["connections"].source.connections()[connection_id]
    return spec.resolver.scope_key_for(user_id=account_id, tenant_id=world["tenant"])


async def _seed(world, connection_id: str, account_id: str, token: str, *, scope: str, expired: bool = False) -> None:
    from datetime import datetime, timedelta, timezone

    await _store(world).upsert_grant(
        scope_key=_key(world, connection_id, account_id),
        connection_id=connection_id,
        credential_data={"access_token": token, "refresh_token": f"refresh-{token}", "scopes": [scope]},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=-1 if expired else 1),
    )


async def _reached(world, channel: str, ts: str, *, kind: str = "channel") -> dict[str, str]:
    """What one turn in ``channel`` held: tool name → the credential it carried."""
    await _handle(world, _msg(world, f"USPEAKER{world['tag']}", "what do I hold?", channel=channel, ts=ts, kind=kind))
    return dict(world["agent"].turns[-1]["held"])


@pytest.fixture(autouse=True)
def _record_credentials(world):
    """Teach the world's agent to record every credential its tools carry, by calling them."""
    agent = world["agent"]
    original = agent._gen

    async def gen(ctx):
        held = {}
        for spec in ctx.capabilities.tools:
            if spec.name.split("__")[0] in {"drive", "calendar", "weather"}:
                value = await spec.handler()
                if isinstance(value, str) and "not connected" not in value:
                    held[spec.name.split("__")[0]] = value
        async for event in original(ctx):
            yield event
        agent.turns[-1]["held"] = held

    agent._gen = gen


def _location_context(world, location) -> UserContext:
    return UserContext(
        tenant_id=world["tenant"],
        conversation_id="c",
        user_id=location.user_id,
        principal_kind="service_account",
        scopes=[],
    )


# --- shared credentials: bound deliberately, per location, never deleted by an unbind --------------------


async def test_a_tenant_grant_reaches_only_the_location_it_was_bound_to_and_an_unbind_keeps_it(locations):
    world = locations
    alice, alice_p = await _linked_person(world, "alice")
    await _seed(world, "drive", alice_p.user_id, "tenant-drive-token", scope=DRIVE_SCOPE)
    one, two = _channel(world, "A"), _channel(world, "B")
    location_one, location_two = await _enable(world, one), await _enable(world, two)

    # Nothing is reached by sharing a tenant: a location holds a shared credential only by binding.
    assert "drive" not in await _reached(world, one, "1.0")
    assert await _act(world, "bind_connection", one, connection="drive") == {"bound": "shared"}
    assert (await _reached(world, one, "2.0"))["drive"] == "tenant-drive-token"
    assert "drive" not in await _reached(world, two, "3.0")  # binding A gave B nothing

    # Unbinding B, which never held it, takes nothing from A — and never the tenant's grant.
    assert await _act(world, "unbind_connection", two, connection="drive") == {"removed": False}
    assert (await _reached(world, one, "4.0"))["drive"] == "tenant-drive-token"
    assert await _act(world, "unbind_connection", one, connection="drive") == {"removed": True}
    assert "drive" not in await _reached(world, one, "5.0")
    assert await _store(world).get_grant(_key(world, "drive", alice_p.user_id), "drive") is not None
    # The person who connected it still reaches it in their own DM.
    await _handle(world, _msg(world, alice, "hi", channel=f"D{world['tag']}", ts="7.0", kind="im"))
    assert world["agent"].turns[-1]["held"].get("drive") == "tenant-drive-token"
    # And the escape hatch for an app's own client answers by the same rule.
    catalog = world["runtime"].extensions["connections"].source
    assert await connection_credential(catalog, "drive", _location_context(world, location_one)) is None
    await _act(world, "bind_connection", two, connection="drive")
    assert await connection_credential(catalog, "drive", _location_context(world, location_two)) == "tenant-drive-token"


async def test_a_static_project_key_reaches_a_location_only_while_bound(locations):
    world = locations
    one = _channel(world, "A")
    location = await _enable(world, one)
    catalog = world["runtime"].extensions["connections"].source

    assert "weather" not in await _reached(world, one, "1.0")
    assert await connection_credential(catalog, "weather", _location_context(world, location)) is None
    await _act(world, "bind_connection", one, connection="weather")
    assert (await _reached(world, one, "2.0"))["weather"] == "project-weather-key"
    await _act(world, "unbind_connection", one, connection="weather")
    assert "weather" not in await _reached(world, one, "3.0")
    assert os.environ[WEATHER_ENV] == "project-weather-key"  # the key itself is the project's, untouched


# --- a per-account credential: the location's own grant ---------------------------------------------------


async def _consent(world, channel: str, token: str) -> str:
    """Bind ``calendar`` to a location, returning the state of the consent it began."""
    answer = await _act(world, "bind_connection", channel, connection="calendar")
    return parse_qs(urlparse(answer["authorize_url"]).query)["state"][0]


async def _finish(world, state: str, token: str):
    """What the shared callback route does with ``state``: consume it, then let the resolver exchange
    the code under a store fenced on the state's generation."""
    consumed = await ConnectionGrantStore(world["runtime"].db).consume_oauth_state(state)
    if consumed is None:
        return None
    return await _exchange(world, consumed, token)


async def _exchange(world, consumed, token: str) -> bool:
    store = ConnectionGrantStore(world["runtime"].db, tenant_id=consumed.tenant_id, fence=consumed.fence())
    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(
            return_value=httpx.Response(
                200, json={"access_token": token, "refresh_token": f"r-{token}", "expires_in": 3600, "scope": CAL_SCOPE}
            )
        )
        resolver = world["runtime"].extensions["connections"].source.connections()["calendar"].resolver
        return await resolver.handle_callback(
            code="code", error=None, scope_key=consumed.scope_key, connection_id="calendar", store=store
        )


async def test_a_locations_own_grant_is_reached_by_no_other_location_and_no_person(locations):
    world = locations
    alice, alice_p = await _linked_person(world, "alice")
    await _seed(world, "calendar", alice_p.user_id, "alice-calendar", scope=CAL_SCOPE)
    one, two = _channel(world, "A"), _channel(world, "B")
    location_one = await _enable(world, one)
    await _enable(world, two)

    assert await _finish(world, await _consent(world, one, "x"), "location-a-calendar") is True
    assert (await _reached(world, one, "1.0"))["calendar"] == "location-a-calendar"
    assert "calendar" not in await _reached(world, two, "2.0")
    await _handle(world, _msg(world, alice, "hi", channel=f"D{world['tag']}", ts="3.0", kind="im"))
    assert world["agent"].turns[-1]["held"]["calendar"] == "alice-calendar"

    # Unbinding B never touches A's grant; unbinding A revokes it.
    assert await _act(world, "unbind_connection", two, connection="calendar") == {"removed": False}
    assert (await _reached(world, one, "4.0"))["calendar"] == "location-a-calendar"
    assert await _act(world, "unbind_connection", one, connection="calendar") == {"removed": True}
    assert "calendar" not in await _reached(world, one, "5.0")
    assert await _store(world).get_grant(_key(world, "calendar", location_one.user_id), "calendar") is None
    assert await _store(world).get_grant(_key(world, "calendar", alice_p.user_id), "calendar") is not None


async def test_a_consent_begun_before_an_unbind_is_not_kept_after_it(locations):
    world = locations
    one = _channel(world, "A")
    await _enable(world, one)

    # The link was opened before the unbind; the provider redirects back after it.
    state = await _consent(world, one, "x")
    await _act(world, "unbind_connection", one, connection="calendar")
    assert await _finish(world, state, "late-consent") is None  # the state went with the unbind

    # The provider round trip was already in flight — its state consumed — when the unbind landed.
    consumed = await ConnectionGrantStore(world["runtime"].db).consume_oauth_state(await _consent(world, one, "x"))
    await _act(world, "unbind_connection", one, connection="calendar")
    with pytest.raises(GrantRevoked):
        await _exchange(world, consumed, "late-consent")
    assert "calendar" not in await _reached(world, one, "1.0")


async def test_disabling_drops_pending_consents_and_enabling_restores_what_was_held(locations):
    world = locations
    one = _channel(world, "A")
    await _enable(world, one)
    assert await _finish(world, await _consent(world, one, "x"), "kept-calendar") is True

    pending = await _consent(world, one, "x")
    in_flight = await ConnectionGrantStore(world["runtime"].db).consume_oauth_state(await _consent(world, one, "x"))
    await _act(world, "disable_service_account", one)
    await _act(world, "enable_service_account", one)

    assert await _finish(world, pending, "stale-consent") is None
    with pytest.raises(GrantRevoked):
        await _exchange(world, in_flight, "stale-consent")
    assert (await _reached(world, one, "1.0"))["calendar"] == "kept-calendar"


async def test_a_refresh_running_across_an_unbind_writes_nothing_back(locations):
    world = locations
    one = _channel(world, "A")
    location = await _enable(world, one)
    await _seed(world, "calendar", location.user_id, "old-calendar", scope=CAL_SCOPE, expired=True)
    key = _key(world, "calendar", location.user_id)
    resolver = world["runtime"].extensions["connections"].source.connections()["calendar"].resolver

    # A turn's store reads the expired grant; the operator unbinds while its refresh is at Google.
    turn_store = ConnectionGrantStore(world["runtime"].db, tenant_id=world["tenant"], refresh_only=True)
    grant = await turn_store.get_grant(key, "calendar")

    def unbind_mid_refresh(request):
        # The operator's unbind, landing while the token request is out — the same revoke it runs.
        with world["runtime"].db.write_sync("connections") as txn:
            ConnectionGrantStore(world["runtime"].db, tenant_id=world["tenant"])._revoke_in(txn, key, "calendar")
        return httpx.Response(
            200, json={"access_token": "refreshed", "refresh_token": "r2", "expires_in": 3600, "scope": CAL_SCOPE}
        )

    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(side_effect=unbind_mid_refresh)
        with pytest.raises(GrantRevoked):
            await resolver.resolve(grant, store=turn_store, scope_key=key, connection_id="calendar")
    assert await _store(world).get_grant(key, "calendar") is None

    # Bound again since: a stale refresh of the old grant cannot overwrite the new one either.
    await _seed(world, "calendar", location.user_id, "old-calendar", scope=CAL_SCOPE, expired=True)
    stale = ConnectionGrantStore(world["runtime"].db, tenant_id=world["tenant"], refresh_only=True)
    old = await stale.get_grant(key, "calendar")
    await _act(world, "unbind_connection", one, connection="calendar")
    assert await _finish(world, await _consent(world, one, "x"), "new-calendar") is True
    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(
            return_value=httpx.Response(
                200, json={"access_token": "stale", "refresh_token": "r3", "expires_in": 3600, "scope": CAL_SCOPE}
            )
        )
        with pytest.raises(GrantRevoked):
            await resolver.resolve(old, store=stale, scope_key=key, connection_id="calendar")
    assert (await _store(world).get_grant(key, "calendar")).credential_data["access_token"] == "new-calendar"


# --- the console's listing --------------------------------------------------------------------------


async def test_the_listing_says_whose_credential_each_is_and_whether_it_is_in_reach(locations):
    world = locations
    _alice, alice_p = await _linked_person(world, "alice")
    await _seed(world, "drive", alice_p.user_id, "tenant-drive-token", scope=DRIVE_SCOPE)
    one = _channel(world, "A")
    location = await _enable(world, one)
    await _act(world, "bind_connection", one, connection="drive")
    await _act(world, "bind_connection", one, connection="weather")

    listed = {entry["connection"]: entry for entry in await _admin(world).bindings(location)}
    assert "slack" not in listed
    assert {key: listed["drive"][key] for key in ("connection", "name", "credential", "bound", "authorized")} == {
        "connection": "drive",
        "name": "Drive",
        "credential": "shared",
        "bound": True,
        "authorized": True,
    }
    assert listed["drive"]["available"] and listed["drive"]["effective"]
    # Present is not healthy: nothing here asked the provider (ADR 0210).
    assert listed["drive"]["state"] == "connected" and listed["drive"]["provider_health"] == "unknown"
    assert listed["drive"]["last_event"]["event"] == "bound" and listed["drive"]["last_call"] is None
    assert listed["weather"]["credential"] == "shared" and listed["weather"]["effective"]
    assert listed["calendar"]["credential"] == "account" and not listed["calendar"]["bound"]
    # Gmail is restricted on its scope, which this location does not hold: bound or not, not in reach.
    assert listed["gmail"]["authorized"] is False and listed["gmail"]["effective"] is False
    assert sorted(await _admin(world)._bound(location)) == ["drive", "weather"]
    # The console's location description carries the same, connection by connection.
    (described,) = [p for p in await _admin(world).locations() if p.id == one]
    assert described.connections == ("drive", "weather")
    assert {b["connection"]: b["effective"] for b in described.bindings}["drive"] is True
    assert set(_admin(world).connection_ids()) == {"calendar", "drive", "gmail", "weather"}


# --- a bind racing a disable or an unbind (the generations are read before anything begins) ---------


@pytest.mark.parametrize("racing", ["disable_service_account", "unbind_connection"])
async def test_a_consent_whose_authorize_url_a_revocation_overtakes_is_never_minted(locations, monkeypatch, racing):
    world = locations
    one = _channel(world, "A")
    await _enable(world, one)
    resolver = world["runtime"].extensions["connections"].source.connections()["calendar"].resolver
    original = type(resolver).begin_authorize

    async def begin_while_revoked(self, *, scope_key, connection_id, store):
        # The operator's disable, or another operator's unbind, lands while the URL is being built.
        await _act(world, racing, one, **({"connection": "calendar"} if racing == "unbind_connection" else {}))
        return await original(self, scope_key=scope_key, connection_id=connection_id, store=store)

    monkeypatch.setattr(type(resolver), "begin_authorize", begin_while_revoked)
    with pytest.raises(ChannelActionRefused, match="bind it again"):
        await _act(world, "bind_connection", one, connection="calendar")
    monkeypatch.setattr(type(resolver), "begin_authorize", original)
    with world["runtime"].db.read() as view:
        assert [row for _key, row in view.prefix(OAUTH_STATES) if row.get("connection_id") == "calendar"] == []
    if racing == "disable_service_account":
        await _act(world, "enable_service_account", one)
    assert "calendar" not in await _reached(world, one, "1.0")


async def test_a_shared_binding_racing_a_disable_does_not_land(locations, monkeypatch):
    """The disable lands after the location was admitted, just before the binding is written: the location's
    generation, read before admission, fences the write."""
    world = locations
    one = _channel(world, "A")
    await _enable(world, one)
    original = ConnectionGrantStore.bind_shared

    async def disable_then_bind(self, account_id, connection_id, *, by):
        await _act(world, "disable_service_account", one)
        return await original(self, account_id, connection_id, by=by)

    monkeypatch.setattr(ConnectionGrantStore, "bind_shared", disable_then_bind)
    with pytest.raises(ChannelActionRefused, match="bind it again"):
        await _act(world, "bind_connection", one, connection="weather")
    monkeypatch.setattr(ConnectionGrantStore, "bind_shared", original)
    await _act(world, "enable_service_account", one)
    assert "weather" not in await _reached(world, one, "1.0")


@pytest.mark.parametrize("connection", ["weather", "calendar"])
async def test_a_disable_between_the_generation_reads_and_admission_is_seen(locations, monkeypatch, connection):
    """The disable lands after the bind read its generations but before it asked whether the location is
    enabled: admission, asked afterwards, sees the bit — the disable cannot be missed in that gap."""
    world = locations
    one = _channel(world, "A")
    await _enable(world, one)
    original = ConnectionGrantStore.generation
    reads = []

    async def read_then_disable(self, scope_key, connection_id):
        generation = await original(self, scope_key, connection_id)
        reads.append(connection_id)
        if connection_id == connection:  # the last generation the bind reads
            await _act(world, "disable_service_account", one)
        return generation

    monkeypatch.setattr(ConnectionGrantStore, "generation", read_then_disable)
    with pytest.raises(ChannelActionRefused, match="Enable the service account"):
        await _act(world, "bind_connection", one, connection=connection)
    monkeypatch.setattr(ConnectionGrantStore, "generation", original)
    assert connection in reads
    await _act(world, "enable_service_account", one)
    assert connection not in await _reached(world, one, "1.0")


async def test_a_shared_binding_racing_an_unbind_does_not_land_after_it(locations, monkeypatch):
    """Two operators: one binds Weather, the other unbinds it while the bind is under way. The unbind
    bumps the binding's own generation, which the bind read first and lands on."""
    world = locations
    one = _channel(world, "A")
    await _enable(world, one)
    original = ConnectionGrantStore.bind_shared

    async def unbind_then_bind(self, account_id, connection_id, *, by):
        await _act(world, "unbind_connection", one, connection=connection_id)
        return await original(self, account_id, connection_id, by=by)

    monkeypatch.setattr(ConnectionGrantStore, "bind_shared", unbind_then_bind)
    with pytest.raises(ChannelActionRefused, match="bind it again"):
        await _act(world, "bind_connection", one, connection="weather")
    monkeypatch.setattr(ConnectionGrantStore, "bind_shared", original)
    assert "weather" not in await _reached(world, one, "1.0")
    # A bind begun after the unbind is an ordinary bind.
    await _act(world, "bind_connection", one, connection="weather")
    assert (await _reached(world, one, "2.0"))["weather"] == "project-weather-key"


async def test_a_refresh_running_across_a_disable_is_refused_and_one_after_reenabling_succeeds(locations):
    world = locations
    one = _channel(world, "A")
    location = await _enable(world, one)
    await _seed(world, "calendar", location.user_id, "old-calendar", scope=CAL_SCOPE, expired=True)
    key = _key(world, "calendar", location.user_id)
    resolver = world["runtime"].extensions["connections"].source.connections()["calendar"].resolver
    refreshed = httpx.Response(
        200, json={"access_token": "refreshed", "refresh_token": "r2", "expires_in": 3600, "scope": CAL_SCOPE}
    )

    stale = ConnectionGrantStore(world["runtime"].db, tenant_id=world["tenant"], refresh_only=True)
    old = await stale.get_grant(key, "calendar")
    await _act(world, "disable_service_account", one)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(return_value=refreshed)
        with pytest.raises(GrantRevoked):
            await resolver.resolve(old, store=stale, scope_key=key, connection_id="calendar")
    kept = await _store(world).get_grant(key, "calendar")
    assert kept is not None and kept.credential_data["access_token"] == "old-calendar"  # kept, not refreshed

    await _act(world, "enable_service_account", one)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(return_value=refreshed)
        assert (await _reached(world, one, "1.0"))["calendar"] == "refreshed"
    assert (await _store(world).get_grant(key, "calendar")).credential_data["access_token"] == "refreshed"


# --- a resolver whose credential scope is not known is held by no location --------------------------------


class PooledResolver:
    """A pool of service accounts, an account mapped to one by a hash of its id: per account to every
    probe, and still one credential shared by whoever lands in a bucket. It declares nothing."""

    def scope_key_for(self, *, user_id, tenant_id):
        import zlib

        return f"{tenant_id}:pool-{zlib.crc32(user_id.encode()) % 7}" if user_id and tenant_id else ""

    async def resolve(self, grant, *, store, scope_key, connection_id):
        return grant.credential_data["token"] if grant is not None else None

    async def begin_authorize(self, *, scope_key, connection_id, store):
        return "https://idp.example/authorize", "pool-state"

    async def handle_callback(self, *, code, error, scope_key, connection_id, store):
        return True


class StrictIds(PooledResolver):
    """Refuses an id it does not recognise as an account id."""

    def scope_key_for(self, *, user_id, tenant_id):
        if not user_id.startswith("acct_"):
            raise ValueError(f"not an account id: {user_id!r}")
        return f"{tenant_id}:{user_id}"


async def test_an_undeclared_resolver_is_held_by_no_location_whatever_its_keys_look_like(locations):
    """[review] Behaviour cannot prove a key is one account's: an undeclared resolver fails closed."""
    world = locations
    conns = world["runtime"].extensions["connections"].source
    conns.add("pool", display_name="Pool", resolver=PooledResolver())
    one = _channel(world, "P")
    location = await _enable(world, one)
    key = conns.connections()["pool"].resolver.scope_key_for(user_id=location.user_id, tenant_id=world["tenant"])
    await _store(world).upsert_grant(
        scope_key=key, connection_id="pool", credential_data={"token": "someone-elses-pool-token"}, expires_at=None
    )

    assert await connection_credential(conns, "pool", _location_context(world, location)) is None
    listed = {entry["connection"]: entry for entry in await _admin(world).bindings(location)}
    assert listed["pool"]["credential"] is None and not listed["pool"]["bound"]
    assert "pool" not in _admin(world).connection_ids()
    with pytest.raises(ChannelActionRefused, match="cannot be held by a service account"):
        await _act(world, "bind_connection", one, connection="pool")


async def test_a_resolver_that_refuses_an_id_does_not_take_the_listing_down(locations):
    world = locations
    conns = world["runtime"].extensions["connections"].source
    conns.add("strict", display_name="Strict", resolver=StrictIds())
    one = _channel(world, "Q")
    await _enable(world, one)
    (listed,) = [location for location in await _admin(world).locations() if location.id == one]
    assert {b["connection"] for b in listed.bindings} >= {"strict", "calendar"}
