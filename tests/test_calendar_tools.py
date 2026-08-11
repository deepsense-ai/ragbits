"""``examples/_shared/calendar_tools.py``: GoogleCalendarTools degrades gracefully on network
failure, and quotes event_id before building a request path.

``calendar_tools.py`` isn't part of the ragbits workspace (it's the standalone tool class shared
verbatim by the travel examples) — imported here the same way the manual verification during
development did: insert its directory onto ``sys.path`` before importing it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
import respx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "_shared"))

# ty can't statically follow the sys.path.insert above (it's a runtime-only mechanism for
# importing this standalone example module, not a workspace package) — the tests below prove the
# import resolves correctly at runtime.
from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

CALENDAR_API = "https://www.googleapis.com/calendar/v3"

# Creating an event without an explicit `timezone` costs a calendar-metadata lookup (that's what
# supplies the `timeZone` the API demands alongside a naive dateTime). Tests that aren't *about*
# timezones pass this explicitly, so they exercise the POST alone.
TZ = "Europe/Warsaw"


@pytest.fixture
def tools() -> GoogleCalendarTools:
    return GoogleCalendarTools(access_token="tok123")


async def test_create_event_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(side_effect=httpx.ConnectError("boom"))
        result = await tools.create_calendar_event(summary="Flight", date="2026-08-01", timezone=TZ)
    assert result == "Could not reach Google Calendar — please try again."


async def test_list_events_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{CALENDAR_API}/calendars/primary/events").mock(side_effect=httpx.TimeoutException("boom"))
        result = await tools.list_calendar_events(date_from="2026-08-01", date_to="2026-08-02")
    assert result == [{"error": "Could not reach Google Calendar — please try again."}]


async def test_cancel_event_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.delete(url__regex=rf"{CALENDAR_API}/calendars/primary/events/.*").mock(
            side_effect=httpx.ConnectError("boom")
        )
        result = await tools.cancel_calendar_event(event_id="evt-1")
    assert result == "Could not reach Google Calendar — please try again."


async def test_cancel_event_quotes_event_id_in_path(tools):
    """A malformed/hallucinated event_id containing a '/' must not change the request path."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.delete(url__regex=rf"{CALENDAR_API}/calendars/primary/events/.*").mock(
            return_value=httpx.Response(204)
        )
        await tools.cancel_calendar_event(event_id="weird/id with space")
    # `.path` decodes percent-escapes back for convenience; `.raw_path` is what's actually sent on
    # the wire — that's what proves the '/' didn't reshape the request's path structure.
    raw_path = route.calls[0].request.url.raw_path.decode()
    assert raw_path == "/calendar/v3/calendars/primary/events/weird%2Fid%20with%20space"


async def test_create_event_success_still_works(tools):
    """Sanity check the happy path still works after routing calls through `_request`."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(
            return_value=httpx.Response(200, json={"id": "evt-123"})
        )
        result = await tools.create_calendar_event(summary="Flight", date="2026-08-01", timezone=TZ)
    assert "evt-123" in result


async def test_create_event_duplicate_message_is_actionable(tools):
    """A 409 (deterministic-id collision) must not be a dead end — the message should tell the
    agent how to still add a genuinely separate event with the same title/date if that's what was
    actually wanted, not just declare "nothing to do"."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(return_value=httpx.Response(409))
        result = await tools.create_calendar_event(summary="Flight", date="2026-08-01", timezone=TZ)
    assert "already exists" in result
    assert "distinguishing detail" in result


async def test_create_event_always_sends_an_explicit_timezone(tools):
    """A naive dateTime with no `timeZone` alongside it is not valid RFC3339, and the Calendar API
    400s on it. Whatever else happens, both ends of the event must carry a timezone."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(
            return_value=httpx.Response(200, json={"id": "evt-123"})
        )
        await tools.create_calendar_event(summary="Flight", date="2026-08-01", timezone=TZ)
    body = json.loads(route.calls[0].request.content)
    assert body["start"] == {"dateTime": "2026-08-01T09:00:00", "timeZone": TZ}
    assert body["end"] == {"dateTime": "2026-08-01T10:00:00", "timeZone": TZ}


async def test_create_event_defaults_to_the_calendars_own_timezone(tools):
    """With no explicit timezone the tool looks the calendar's own one up, rather than sending a
    naive dateTime (a guaranteed 400) or silently assuming UTC (an event at the wrong hour)."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{CALENDAR_API}/calendars/primary").mock(
            return_value=httpx.Response(200, json={"timeZone": "Asia/Tokyo"})
        )
        route = respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(
            return_value=httpx.Response(200, json={"id": "evt-123"})
        )
        result = await tools.create_calendar_event(summary="Flight", date="2026-08-01")
    body = json.loads(route.calls[0].request.content)
    assert body["start"]["timeZone"] == "Asia/Tokyo"
    assert body["end"]["timeZone"] == "Asia/Tokyo"
    assert "evt-123" in result


async def test_create_event_looks_the_timezone_up_at_most_once(tools):
    """The lookup is cached for the life of the instance — and one instance is one agent turn, so
    creating three events costs one metadata call, not three."""
    with respx.mock(assert_all_called=True) as respx_mock:
        lookup = respx_mock.get(f"{CALENDAR_API}/calendars/primary").mock(
            return_value=httpx.Response(200, json={"timeZone": "Asia/Tokyo"})
        )
        respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(
            return_value=httpx.Response(200, json={"id": "evt-123"})
        )
        for day in ("2026-08-01", "2026-08-02", "2026-08-03"):
            await tools.create_calendar_event(summary="Flight", date=day)
    assert lookup.call_count == 1


async def test_create_event_with_explicit_timezone_skips_the_lookup(tools):
    with respx.mock(assert_all_called=False) as respx_mock:
        lookup = respx_mock.get(f"{CALENDAR_API}/calendars/primary").mock(
            return_value=httpx.Response(200, json={"timeZone": "Asia/Tokyo"})
        )
        respx_mock.post(f"{CALENDAR_API}/calendars/primary/events").mock(
            return_value=httpx.Response(200, json={"id": "evt-123"})
        )
        await tools.create_calendar_event(summary="Flight", date="2026-08-01", timezone=TZ)
    assert not lookup.called


async def test_create_event_asks_for_a_timezone_when_it_cannot_be_resolved(tools):
    """An unreadable calendar must not become a wrong-time event: no POST is attempted, and the
    agent is told how to recover (ask the user, retry with `timezone=`)."""
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get(f"{CALENDAR_API}/calendars/primary").mock(return_value=httpx.Response(500))
        create = respx_mock.post(f"{CALENDAR_API}/calendars/primary/events")
        result = await tools.create_calendar_event(summary="Flight", date="2026-08-01")
    assert not create.called
    assert "timezone" in result and "`timezone`" in result


async def test_create_event_timezone_lookup_401_reports_reauth_not_a_timezone_problem(tools):
    """A revoked token surfacing during the timezone lookup is a reconnect problem, and must be
    reported as one — telling the user to supply a timezone would send them down a dead end."""
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get(f"{CALENDAR_API}/calendars/primary").mock(return_value=httpx.Response(401))
        create = respx_mock.post(f"{CALENDAR_API}/calendars/primary/events")
        result = await tools.create_calendar_event(summary="Flight", date="2026-08-01")
    assert not create.called
    assert result == "Google Calendar access has expired or was revoked — reconnect it in the widget and try again."
