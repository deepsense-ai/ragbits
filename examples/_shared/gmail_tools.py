"""Gmail tools, gated behind the ``google-gmail`` connection.

The sibling of ``calendar_tools.py``, written to the same contract and shared the same way: a
plain class with no agent-SDK import, registered in a ``server.py`` with
``conns.tools("google-gmail")(GmailTools)``. The framework injects an already-refreshed
``access_token`` per turn (see ``rb2.connections.resolve_connected_tools``) and exposes every
public async method below as an agent tool — but only for a user who has connected Gmail.

**A separate connection from ``google-calendar``, deliberately**, even though both run on the same
Google OAuth2 client (``OAuth2Resolver`` falls back to ``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``
for the built-in ``GOOGLE`` provider, so there is nothing extra to configure). Two reasons, and both
are the point of connections rather than an implementation detail:

- **Opt-in is per capability.** Grants are stored one row per ``(scope_key, connection_id)``, so a
  user who wants calendar writes but not mailbox access gets exactly that — two Connect buttons,
  two independent consent screens, two independent Disconnects.
- **Widening an existing connection's scopes disconnects everyone on it.**
  ``OAuth2Resolver.resolve`` re-checks the declared scopes against the stored grant on every turn,
  so adding a Gmail scope to ``google-calendar`` would make every already-stored calendar grant
  scope-short — the panel would read Disconnected for every existing user until each re-consented.

**Drafts, never sends.** ``create_email_draft`` writes a draft the user opens and sends themselves.
Connection tools have no approval gate — there is no confirmation-hook equivalent on the
capability path, so a tool the model can call is a tool the model can call unprompted — and sending
mail on someone's behalf is not something to do without a human in the loop. A draft is the same
capability with the irreversible half left to the user.

Talks to the Gmail v1 REST API with plain ``httpx``, like ``calendar_tools.py``, so no
``google-api-python-client`` dependency is needed.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

GMAIL_API = "https://gmail.googleapis.com/gmail/v1"
_ME = "me"
_REAUTH_HINT = "Gmail access has expired or was revoked — reconnect it in the widget and try again."
_UNREACHABLE_HINT = "Could not reach Gmail — please try again."

#: Hard cap on how many messages one search reads metadata for. Each hit costs its own API call
#: (the list endpoint returns bare ids), so an unbounded `max_results` is an unbounded fan-out on
#: the turn's latency — and a model asked for "my flight confirmations" will happily pass 500.
_MAX_RESULTS = 10

#: Truncation point for a message body handed back to the model. Marketing mail routinely runs to
#: tens of thousands of characters, and a single tool result that fills the context window is a
#: turn that fails on the *next* call rather than this one.
_MAX_BODY_CHARS = 4000

#: Headers `search_emails` asks for. Gmail returns headers only for the names requested in
#: `format=metadata`, so this list is exactly what the summary rows can show.
_SUMMARY_HEADERS = ("From", "Subject", "Date")


class GmailTools:
    """Search, read, and draft mail in the connected user's Gmail mailbox."""

    def __init__(self, access_token: str) -> None:
        self._token = access_token

    async def search_emails(self, query: str, max_results: int = 5) -> list[dict]:
        """Search the user's mailbox and return matching messages as summary rows.

        Args:
            query: A Gmail search query, in the same syntax as the Gmail search box — e.g.
                ``from:booking.com flight``, ``subject:(confirmation) newer_than:30d``,
                ``has:attachment boarding pass``. Prefer a narrow query over a broad one.
            max_results: How many messages to return, 1-10. Defaults to 5.

        Returns a list of ``{id, from, subject, date, snippet}`` dicts (newest first), or a single
        ``{"error": ...}`` entry if the mailbox could not be read. Pass an ``id`` to
        ``read_email`` to get the full message body.
        """
        # Clamped rather than rejected: an out-of-range count is the model guessing at a limit it
        # was told in prose, not a user error worth spending a turn on.
        wanted = max(1, min(int(max_results or 1), _MAX_RESULTS))
        response = await self._request("GET", f"/users/{_ME}/messages", params={"q": query, "maxResults": wanted})
        if _failed(response):
            return [{"error": self._failure(response, "search Gmail")}]
        messages = response.json().get("messages", [])
        if not messages:
            return []

        # One metadata call per hit, concurrently: sequentially this is `wanted` round trips added
        # to the turn's latency, and they do not depend on each other.
        summaries = await asyncio.gather(*(self._summarize(m.get("id", "")) for m in messages[:wanted]))
        return [summary for summary in summaries if summary is not None]

    async def read_email(self, message_id: str) -> str:
        """Read one message's plain-text body, e.g. to pull the details out of a booking confirmation.

        Args:
            message_id: The message id returned by ``search_emails``.
        """
        path = f"/users/{_ME}/messages/{quote(message_id, safe='')}"
        response = await self._request("GET", path, params={"format": "full"})
        if _failed(response):
            return self._failure(response, "read the message")
        message = response.json()
        headers = _headers_of(message.get("payload", {}))
        body = _plain_text_of(message.get("payload", {})) or message.get("snippet", "")
        if not body:
            return "That message has no readable text body (it may be an attachment-only or HTML-only message)."
        if len(body) > _MAX_BODY_CHARS:
            body = f"{body[:_MAX_BODY_CHARS]}\n\n[... truncated, message continues]"
        return (
            f"From: {headers.get('From', '(unknown)')}\n"
            f"Date: {headers.get('Date', '(unknown)')}\n"
            f"Subject: {headers.get('Subject', '(no subject)')}\n\n"
            f"{body}"
        )

    async def create_email_draft(self, to: list[str], subject: str, body: str) -> str:
        """Save a draft email in the user's Gmail — e.g. an itinerary to send to fellow travellers.

        This creates a **draft only**; it never sends. Tell the user the draft is waiting in Gmail
        for them to review and send.

        Args:
            to: Recipient email addresses.
            subject: The subject line.
            body: The message body as plain text.
        """
        recipients = [address.strip() for address in to if address and address.strip()]
        if not recipients:
            return "No recipient address was given — ask the user who the email should go to and try again."

        message = EmailMessage()
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        # `set_content` picks the transfer encoding and charset, so a body with non-ASCII text
        # (a Polish street name, an accented city) survives the round trip instead of raising.
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")

        response = await self._request("POST", f"/users/{_ME}/drafts", json={"message": {"raw": raw}})
        if _failed(response):
            return self._failure(response, "create the draft")
        draft_id = response.json().get("id")
        return (
            f"Saved a draft to {', '.join(recipients)} with subject {subject!r} (id: {draft_id}). "
            "It has not been sent — the user can review and send it from Gmail."
        )

    async def _summarize(self, message_id: str) -> dict | None:
        """One search hit as a summary row. ``None`` when that single message could not be read —
        one unreadable hit (deleted between the list and the fetch, a transient 5xx) must not turn
        a whole successful search into an error."""
        if not message_id:
            return None
        params = [("format", "metadata"), *(("metadataHeaders", name) for name in _SUMMARY_HEADERS)]
        response = await self._request("GET", f"/users/{_ME}/messages/{quote(message_id, safe='')}", params=params)
        if _failed(response):
            status = response.status_code if response is not None else "unreachable"
            logger.info("Skipping Gmail message %s in search results: %s", message_id, status)
            return None
        message = response.json()
        headers = _headers_of(message.get("payload", {}))
        return {
            "id": message.get("id", message_id),
            "from": headers.get("From", ""),
            "subject": headers.get("Subject", ""),
            "date": headers.get("Date", ""),
            "snippet": message.get("snippet", ""),
        }

    def _failure(self, response: httpx.Response | None, action: str) -> str:
        """The message to hand the model for a call :func:`_failed` has already rejected.

        One place, because every tool above owes the model the same three answers: reconnect (the
        grant died), retry (the network did), or a plain statement of what Google said. A tool that
        raises instead kills the whole turn — model output is untrusted input, and a hallucinated
        message id is a normal Tuesday.
        """
        if response is None:
            return _UNREACHABLE_HINT
        if response.status_code in (401, 403):  # noqa: PLR2004
            # 403 here is nearly always `insufficientPermissions` — the grant is live but was
            # narrowed at the provider, which the user fixes the same way as an expired one.
            return _REAUTH_HINT
        if response.status_code == 404:  # noqa: PLR2004
            return "That message no longer exists in the mailbox — it may have been deleted."
        logger.error("Gmail %s failed: HTTP %d — %s", action, response.status_code, response.text[:500])
        return f"Could not {action} (Google API returned {response.status_code})."

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response | None:
        """Issue one Gmail API call; returns ``None`` (logged) on any network-level failure —
        callers treat that the same as a 4xx: a graceful message, never an uncaught exception that
        would fail the whole agent turn."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                return await client.request(method, f"{GMAIL_API}{path}", headers=self._headers(), **kwargs)
        except httpx.HTTPError:
            logger.exception("Gmail API request failed: %s %s", method, path)
            return None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


def _failed(response: httpx.Response | None) -> bool:
    """Whether a call needs :meth:`GmailTools._failure` to explain it — unreachable, or a 4xx/5xx.

    Split from the message-building so the callers narrow ``response`` to non-``None`` by the usual
    control flow instead of asserting it.
    """
    return response is None or response.status_code >= 400  # noqa: PLR2004


def _headers_of(payload: dict) -> dict[str, str]:
    """A message payload's headers as a plain dict, keyed by the header name Gmail reported."""
    return {header.get("name", ""): header.get("value", "") for header in payload.get("headers", [])}


def _plain_text_of(payload: dict) -> str:
    """The first ``text/plain`` part of a message payload, decoded — ``""`` if there isn't one.

    Gmail nests parts arbitrarily deep (``multipart/mixed`` wrapping a ``multipart/alternative``
    wrapping the text), so this walks rather than looking one level down. HTML-only mail yields
    ``""`` and the caller falls back to Gmail's own ``snippet`` rather than shipping a wall of
    markup into the model's context.
    """
    if payload.get("mimeType") == "text/plain":
        if text := _decode(payload.get("body", {}).get("data", "")):
            return text
    for part in payload.get("parts", []):
        if text := _plain_text_of(part):
            return text
    return ""


def _decode(data: str) -> str:
    """Gmail's base64url body data as text. ``""`` on anything malformed — a body we cannot decode
    is a body the tool reports as absent, never an exception into the turn."""
    if not data:
        return ""
    try:
        # Gmail strips base64 padding; `urlsafe_b64decode` requires it.
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
    except (binascii.Error, ValueError):
        logger.warning("Could not decode a Gmail message body")
        return ""
