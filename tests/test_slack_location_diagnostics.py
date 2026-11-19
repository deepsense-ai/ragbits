"""[ADR 0210] A location's connection lifecycle as the console reads it — missing permission, never bound,
consent pending, connected, unavailable, revoked — and the evidence beside it, observed only by the
location's own turns and fenced to the credential they observed.

Driven through real location turns: the agent calls the connection's tools, rb2-connections resolves
the location's credential (its token endpoint faked with respx, nothing else). Pinned: *connected* is a
credential present, never a provider's health (always ``unknown``); a tool call's outcome is
recorded as that and changes no state; a credential that could not be refreshed is *unavailable*
while still bound; an observation from before an unbind, a rebind or a reconnect is neither written
nor read about the credential after it; every lifecycle event lands in the transaction that made the
change, so an earlier operation finishing late cannot overwrite a later one's; a cancelled consent's
callback lands nothing; and a tenant erase takes the evidence with it.
"""

# ruff: noqa: F811 — `locations` and `world` are imported as the fixtures these tests build on

from __future__ import annotations

import httpx
import pytest
import respx
from rb2.connections.store import (
    SERVICE_ACCOUNT_EVENTS,
    SERVICE_ACCOUNT_RESULTS,
    ConnectionGrantStore,
    erase_tenant,
)
from rb2.connections.tools import resolve_connected_tools
from rb2.core.registration import UserContext
from rb2.db import Context

from tests.test_slack_location_connections import (  # noqa: F401 — the fixtures these tests build on
    CAL_SCOPE,
    TOKEN_URL,
    _consent,
    _finish,
    _key,
    _reached,
    _record_credentials,
    _seed,
    _store,
    locations,
)
from tests.test_slack_locations import _act, _admin, _channel, _enable, world  # noqa: F401


class FlakyTools:
    def __init__(self, key: str) -> None:
        self.key = key

    async def flaky_lookup(self) -> str:
        """Fails before it reaches any provider."""
        raise ValueError("bad input")


async def _listed(state, location) -> dict:
    return {entry["connection"]: entry for entry in await _admin(state).bindings(location)}


async def test_present_is_connected_and_a_tool_call_is_evidence_not_health(locations):
    state = locations
    channel = _channel(state, "OK")
    location = await _enable(state, channel)
    assert (await _listed(state, location))["weather"]["state"] == "unbound"
    await _act(state, "bind_connection", channel, connection="weather")
    assert (await _reached(state, channel, "1.0"))["weather"] == "project-weather-key"

    weather = (await _listed(state, location))["weather"]
    assert weather["state"] == "connected" and weather["provider_health"] == "unknown"
    assert weather["last_call"]["outcome"] == "answered" and weather["last_credential"]["outcome"] == "resolved"
    assert "fence" not in weather["last_call"] and "tenant_id" not in weather["last_call"]


async def test_a_raising_tool_is_recorded_by_type_and_changes_no_state(locations):
    state = locations
    conns = state["runtime"].extensions["connections"].source
    weather = conns.connections()["weather"]
    conns.add("flaky", display_name="Flaky", resolver=type(weather.resolver)(env_var="RAGBITS_TEST_WEATHER_KEY"))
    conns.tools("flaky")(FlakyTools)
    channel = _channel(state, "FLK")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="flaky")
    # The location's turn as the connections extension builds it, and its tool called as an agent would.
    user = UserContext(
        tenant_id=location.tenant_key, conversation_id="c1", user_id=location.user_id, principal_kind="service_account"
    )
    (built,) = [tool for tool in await resolve_connected_tools(conns, user) if tool.connection_id == "flaky"]
    (spec,) = built.specs
    assert "ValueError" in str(await spec.handler())  # guarded: the model hears the type, the turn goes on

    flaky = (await _listed(state, location))["flaky"]
    assert flaky["last_call"]["outcome"] == "raised" and flaky["last_call"]["error"] == "ValueError"
    assert "bad input" not in str(flaky)  # the type, never the message
    assert flaky["state"] == "connected"  # a tool's failure is not the provider's, nor the credential's


async def test_a_credential_that_cannot_be_refreshed_is_unavailable_and_still_bound(locations):
    state = locations
    channel = _channel(state, "REF")
    location = await _enable(state, channel)
    await _seed(state, "calendar", location.user_id, "expired-calendar", scope=CAL_SCOPE, expired=True)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
        held = await _reached(state, channel, "1.0")
    assert "calendar" not in held
    calendar = (await _listed(state, location))["calendar"]
    assert calendar["bound"] and calendar["state"] == "unavailable"
    assert calendar["last_credential"]["outcome"] == "unresolved" and calendar["provider_health"] == "unknown"


async def test_evidence_from_before_an_unbind_says_nothing_after_a_rebind(locations):
    state = locations
    channel = _channel(state, "FEN")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather")
    await _reached(state, channel, "1.0")
    store = _store(state)
    key = _key(state, "weather", location.user_id)
    old_fence = await store.generations(
        [
            store.service_account_fence_key(location.user_id),
            (key, "weather"),
            store.binding_fence_key(location.user_id, "weather"),
        ]
    )

    await _act(state, "unbind_connection", channel, connection="weather")
    unbound = (await _listed(state, location))["weather"]
    assert unbound["state"] == "revoked" and unbound["last_event"]["event"] == "unbound"
    assert unbound["last_call"] is None  # read only while its fence is current
    await _act(state, "bind_connection", channel, connection="weather")
    assert (await _listed(state, location))["weather"]["last_call"] is None

    # An observation in flight across the unbind, landing after the rebind, writes nothing.
    written = await store.observe_service_account_result(
        location.user_id, "weather", kind="call", outcome="raised", error="TimeoutError", fence=old_fence
    )
    assert written is False and (await _listed(state, location))["weather"]["last_call"] is None


async def test_a_consent_pending_is_said_and_cancelling_it_fences_its_callback(locations):
    state = locations
    channel = _channel(state, "PEN")
    location = await _enable(state, channel)
    pending_state = await _consent(state, channel, "x")
    calendar = (await _listed(state, location))["calendar"]
    assert calendar["state"] == "pending" and calendar["pending_until"] is not None
    assert calendar["last_event"]["event"] == "consent_started" and calendar["last_event"]["by"] == "ops@corp.example"

    assert await _act(state, "cancel_consent", channel, connection="calendar") == {"cancelled": True}
    after = (await _listed(state, location))["calendar"]
    assert after["state"] == "unbound" and after["last_event"]["event"] == "consent_cancelled"
    assert await _finish(state, pending_state, "late-token") is None  # the state went with the cancel
    assert await _act(state, "cancel_consent", channel, connection="calendar") == {"cancelled": False}


async def test_a_revoke_is_said_with_who_and_a_reconnect_starts_clean(locations):
    state = locations
    channel = _channel(state, "REV")
    location = await _enable(state, channel)
    assert await _finish(state, await _consent(state, channel, "x"), "first-token") is True
    await _reached(state, channel, "1.0")
    assert (await _listed(state, location))["calendar"]["last_call"]["outcome"] == "answered"
    await _act(state, "unbind_connection", channel, connection="calendar")
    revoked = (await _listed(state, location))["calendar"]
    assert revoked["state"] == "revoked" and revoked["last_event"] == {
        "event": "revoked",
        "by": "ops@corp.example",
        "at": revoked["last_event"]["at"],
    }
    assert await _finish(state, await _consent(state, channel, "y"), "second-token") is True
    again = (await _listed(state, location))["calendar"]
    assert again["state"] == "connected" and again["last_call"] is None  # nothing said of the new grant yet


async def test_an_earlier_operation_finishing_late_never_overwrites_a_later_event(locations, monkeypatch):
    """The event is written in the mutation's own transaction: a bind whose write lands first and an
    unbind after it leave *unbound*, whatever order their surrounding code finishes in."""
    state = locations
    channel = _channel(state, "ORD")
    location = await _enable(state, channel)
    original = ConnectionGrantStore.bind_shared

    async def bind_then_unbind_before_returning(self, account_id, connection_id, *, by):
        await original(self, account_id, connection_id, by=by)
        # Another operator's unbind completes while this bind's caller has not returned yet.
        await _act(state, "unbind_connection", channel, connection=connection_id)

    monkeypatch.setattr(ConnectionGrantStore, "bind_shared", bind_then_unbind_before_returning)
    await _act(state, "bind_connection", channel, connection="weather")
    weather = (await _listed(state, location))["weather"]
    assert not weather["bound"] and weather["last_event"]["event"] == "unbound" and weather["state"] == "revoked"


async def test_a_tenant_erase_takes_the_locations_connection_evidence(locations):
    state = locations
    channel = _channel(state, "ERA")
    location = await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather")
    await _reached(state, channel, "1.0")
    db = state["runtime"].db
    counts = await db.awrite(
        lambda txn: erase_tenant(txn, state["tenant"]), "connections", replicate=Context(state["tenant"])
    )
    assert counts[SERVICE_ACCOUNT_EVENTS.name] == 1 and counts[SERVICE_ACCOUNT_RESULTS.name] == 2
    weather = (await _listed(state, location))["weather"]
    assert weather["last_event"] is None and weather["last_call"] is None and not weather["bound"]


async def test_a_reconsent_without_a_revoke_replaces_the_credential_and_its_evidence(locations):
    """A new consent over a grant still there — no unbind first — is a new credential: what a turn
    observed of the old one is not read about it, an observation in flight lands nothing, and a
    refresh that read the old grant cannot overwrite the replacement."""
    from rb2.connections.store import GrantRevoked

    state = locations
    channel = _channel(state, "RCN")
    location = await _enable(state, channel)
    assert await _finish(state, await _consent(state, channel, "x"), "first-token") is True
    await _reached(state, channel, "1.0")
    assert (await _listed(state, location))["calendar"]["last_call"]["outcome"] == "answered"
    store = _store(state)
    key = _key(state, "calendar", location.user_id)
    old_fence = await store.generations(
        [store.service_account_fence_key(location.user_id), (key, "calendar")], grants=[(key, "calendar")]
    )
    stale = ConnectionGrantStore(state["runtime"].db, tenant_id=state["tenant"], refresh_only=True)
    old_grant = await stale.get_grant(key, "calendar")
    generation = await store.generation(key, "calendar")

    # The operator consents again over the live grant: the generation does not move, the revision does.
    assert await _finish(state, await _consent(state, channel, "y"), "second-token") is True
    assert await store.generation(key, "calendar") == generation
    replaced = (await _listed(state, location))["calendar"]
    assert replaced["state"] == "connected" and replaced["last_call"] is None
    written = await store.observe_service_account_result(
        location.user_id, "calendar", kind="call", outcome="raised", error="TimeoutError", fence=old_fence
    )
    assert written is False

    # The refresh that read the first grant lands after the replacement: refused.
    assert old_grant is not None
    with pytest.raises(GrantRevoked):
        await stale.upsert_grant(
            scope_key=key, connection_id="calendar", credential_data={"access_token": "refreshed-old"}, expires_at=None
        )
    current = await _store(state).get_grant(key, "calendar")
    assert current.credential_data["access_token"] == "second-token"


async def test_an_ordinary_refresh_keeps_the_credentials_evidence(locations):
    state = locations
    channel = _channel(state, "RFR")
    location = await _enable(state, channel)
    assert await _finish(state, await _consent(state, channel, "x"), "first-token") is True
    await _reached(state, channel, "1.0")
    key = _key(state, "calendar", location.user_id)
    refresher = ConnectionGrantStore(state["runtime"].db, tenant_id=state["tenant"], refresh_only=True)
    await refresher.get_grant(key, "calendar")
    await refresher.upsert_grant(
        scope_key=key, connection_id="calendar", credential_data={"access_token": "rotated"}, expires_at=None
    )
    assert (await _listed(state, location))["calendar"]["last_call"]["outcome"] == "answered"
