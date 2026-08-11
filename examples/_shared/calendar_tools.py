"""Google Calendar tools, gated behind the ``google-calendar`` connection.

One canonical tool class, shared verbatim by the Pydantic AI, OpenAI, and Claude travel examples —
the concrete demonstration of the "write a tool once, runs on every SDK" property. Registered in
each ``server.py`` with ``conns.tools("google-calendar")(GoogleCalendarTools)``. The
framework injects an already-refreshed ``access_token`` per turn (see
``rb2.connections.resolve_connected_tools``) and exposes every public async method
below as an agent tool — but only for a user who has connected Google Calendar. Adding another
calendar capability is just adding another method here; there is no OAuth/toolset plumbing to touch,
and nothing here imports any agent SDK.

Talks to the Calendar v3 REST API with plain ``httpx`` (the same style ``rb2-auth`` uses for
Google), so no ``google-api-python-client`` dependency is needed.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

CALENDAR_API = "https://www.googleapis.com/calendar/v3"
_PRIMARY = "primary"
_REAUTH_HINT = "Google Calendar access has expired or was revoked — reconnect it in the widget and try again."
_UNREACHABLE_HINT = "Could not reach Google Calendar — please try again."
_TIMEZONE_HINT = (
    "Could not determine the calendar's timezone — ask the user which timezone the event times are "
    'in and call this tool again with the `timezone` argument (e.g. "Europe/Warsaw").'
)


class GoogleCalendarTools:
    """Create, list, and cancel events on the connected user's primary calendar."""

    def __init__(self, access_token: str) -> None:
        self._token = access_token
        self._calendar_timezone: str | None = None
        self._calendar_timezone_error: str | None = None
        self._calendar_timezone_fetched = False

    async def create_calendar_event(
        self,
        summary: str,
        date: str,
        start_time: str = "09:00",
        end_time: str = "10:00",
        description: str | None = None,
        timezone: str | None = None,
    ) -> str:
        """Create a calendar event, e.g. for a flight or a trip activity.

        Args:
            summary: Short title, e.g. "Flight LO123 to Tokyo".
            date: Event date as ISO ``YYYY-MM-DD`` (e.g. the departure day).
            start_time: Start as 24h ``HH:MM`` local time. Defaults to 09:00.
            end_time: End as 24h ``HH:MM`` local time. Defaults to 10:00.
            description: Optional longer note (flight number, confirmation code, etc.).
            timezone: Optional IANA timezone (e.g. "Europe/Warsaw"). If omitted, the calendar's own
                timezone is used. Ask the user which timezone the times are in if it is unclear.
        """
        # `start_time`/`end_time` are wall-clock times with no UTC offset, so the API rejects them
        # unless an explicit `timeZone` says which wall clock they belong to. Fall back to the
        # calendar's own timezone rather than guessing UTC — an event at the wrong hour is worse
        # than an error the agent can recover from by asking.
        event_timezone = timezone or await self._default_timezone()
        if not event_timezone:
            return self._calendar_timezone_error or _TIMEZONE_HINT
        start: dict[str, str] = {"dateTime": f"{date}T{start_time}:00", "timeZone": event_timezone}
        end: dict[str, str] = {"dateTime": f"{date}T{end_time}:00", "timeZone": event_timezone}
        body: dict[str, object] = {
            "summary": summary,
            "start": start,
            "end": end,
            # Deterministic id from (date, summary): a retried/duplicated tool call collides with the
            # existing event (409) instead of double-booking. Ids are per-calendar, so different users
            # never clash. sha1 hex is a valid Calendar id (charset a-v/0-9, length 5–1024).
            "id": _event_id(date, summary),
        }
        if description:
            body["description"] = description

        response = await self._request("POST", f"/calendars/{_PRIMARY}/events", json=body)
        if response is None:
            return _UNREACHABLE_HINT
        if response.status_code == 401:  # noqa: PLR2004
            return _REAUTH_HINT
        if response.status_code == 409:  # noqa: PLR2004
            return (
                f"An event titled {summary!r} already exists on {date} — nothing changed. "
                "If you meant to add a separate, additional event, ask again with a distinguishing "
                "detail in the title or a different time."
            )
        if response.status_code >= 400:  # noqa: PLR2004
            logger.error("Calendar create failed: HTTP %d — %s", response.status_code, response.text)
            return f"Could not create the calendar event (Google API returned {response.status_code})."
        event = response.json()
        return f"Created calendar event for {summary!r} on {date} (id: {event.get('id')})."

    async def list_calendar_events(self, date_from: str, date_to: str) -> list[dict]:
        """List events between two ISO dates (inclusive), e.g. to check for conflicts.

        Args:
            date_from: Start date as ISO ``YYYY-MM-DD``.
            date_to: End date as ISO ``YYYY-MM-DD``.

        Returns a list of ``{id, summary, start, end}`` dicts, or a single ``{"error": ...}`` entry
        if the calendar could not be read.
        """
        params = {
            "timeMin": f"{date_from}T00:00:00Z",
            "timeMax": f"{date_to}T23:59:59Z",
            "singleEvents": "true",
            "orderBy": "startTime",
        }
        response = await self._request("GET", f"/calendars/{_PRIMARY}/events", params=params)
        if response is None:
            return [{"error": _UNREACHABLE_HINT}]
        if response.status_code == 401:  # noqa: PLR2004
            return [{"error": _REAUTH_HINT}]
        if response.status_code >= 400:  # noqa: PLR2004
            logger.error("Calendar list failed: HTTP %d — %s", response.status_code, response.text)
            return [{"error": f"Could not read the calendar (Google API returned {response.status_code})."}]
        items = response.json().get("items", [])
        return [
            {
                "id": item.get("id"),
                "summary": item.get("summary"),
                "start": item.get("start", {}).get("dateTime") or item.get("start", {}).get("date"),
                "end": item.get("end", {}).get("dateTime") or item.get("end", {}).get("date"),
            }
            for item in items
        ]

    async def cancel_calendar_event(self, event_id: str) -> str:
        """Cancel (delete) a previously created calendar event by its id.

        Args:
            event_id: The event id returned by ``create_calendar_event`` or ``list_calendar_events``.
        """
        path = f"/calendars/{_PRIMARY}/events/{quote(event_id, safe='')}"
        response = await self._request("DELETE", path)
        if response is None:
            return _UNREACHABLE_HINT
        if response.status_code == 401:  # noqa: PLR2004
            return _REAUTH_HINT
        if response.status_code == 404:  # noqa: PLR2004
            return "That event no longer exists — it may already be cancelled."
        if response.status_code not in (200, 204):  # noqa: PLR2004
            logger.error("Calendar cancel failed: HTTP %d — %s", response.status_code, response.text)
            return f"Could not cancel the event (Google API returned {response.status_code})."
        return f"Cancelled calendar event {event_id}."

    async def _default_timezone(self) -> str | None:
        """The primary calendar's own IANA timezone, looked up at most once per instance — and one
        instance is one agent turn, so an event created without an explicit timezone costs a single
        extra API call. ``None`` (with ``_calendar_timezone_error`` set to the message the caller
        should surface) when the calendar could not be read."""
        if self._calendar_timezone_fetched:
            return self._calendar_timezone
        self._calendar_timezone_fetched = True

        response = await self._request("GET", f"/calendars/{_PRIMARY}")
        if response is None:
            self._calendar_timezone_error = _UNREACHABLE_HINT
        elif response.status_code == 401:  # noqa: PLR2004
            self._calendar_timezone_error = _REAUTH_HINT
        elif response.status_code >= 400:  # noqa: PLR2004
            logger.error("Calendar timezone lookup failed: HTTP %d — %s", response.status_code, response.text)
        else:
            self._calendar_timezone = response.json().get("timeZone")
        return self._calendar_timezone

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response | None:
        """Issue one Calendar API call; returns ``None`` (logged) on any network-level failure —
        callers treat that the same as a 4xx: a graceful message, never an uncaught exception that
        would fail the whole agent turn."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                return await client.request(method, f"{CALENDAR_API}{path}", headers=self._headers(), **kwargs)
        except httpx.HTTPError:
            logger.exception("Calendar API request failed: %s %s", method, path)
            return None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


def _event_id(date: str, summary: str) -> str:
    """Deterministic Calendar event id from (date, summary) — hex sha1 is a valid id charset."""
    return hashlib.sha1(f"{date}:{summary}".encode()).hexdigest()  # noqa: S324  (id, not security)
