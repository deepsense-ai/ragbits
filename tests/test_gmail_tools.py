"""``examples/_shared/gmail_tools.py``: GmailTools degrades gracefully, decodes real Gmail payload
shapes, and is servable as a connection tool class on every adapter.

``gmail_tools.py`` isn't part of the ragbits workspace (it's a standalone tool class shared by the
travel examples), so it is imported the way ``test_calendar_tools.py`` imports its sibling: insert
its directory onto ``sys.path`` first.
"""

from __future__ import annotations

import base64
import email
import json
import sys
from pathlib import Path

import httpx
import pytest
import respx
from rb2.core.tools import describe_tools, validation_errors

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "_shared"))

# ty can't statically follow the sys.path.insert above (it's a runtime-only mechanism for
# importing this standalone example module, not a workspace package) — the tests below prove the
# import resolves correctly at runtime.
from gmail_tools import GmailTools  # noqa: E402  # ty: ignore[unresolved-import]

GMAIL_API = "https://gmail.googleapis.com/gmail/v1"
MESSAGES = f"{GMAIL_API}/users/me/messages"
DRAFTS = f"{GMAIL_API}/users/me/drafts"

REAUTH = "Gmail access has expired or was revoked — reconnect it in the widget and try again."
UNREACHABLE = "Could not reach Gmail — please try again."


@pytest.fixture
def tools() -> GmailTools:
    return GmailTools(access_token="tok123")


def _b64(text: str) -> str:
    """Gmail's body encoding: base64url with the padding stripped."""
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _metadata(message_id: str, sender: str, subject: str, snippet: str = "…") -> dict:
    return {
        "id": message_id,
        "snippet": snippet,
        "payload": {
            "headers": [
                {"name": "From", "value": sender},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": "Tue, 01 Sep 2026 10:00:00 +0200"},
            ]
        },
    }


# --- the class is servable at all ----------------------------------------------------------------


def test_gmail_tools_passes_boot_validation():
    """What ``app.use(conns)`` runs at startup. This is the test that catches an unserveable
    signature (a `dict` parameter, an unannotated one, a name over 64 chars) at the same moment the
    server would — before anyone has to start it and connect an account to find out."""
    assert validation_errors({"google-gmail": GmailTools}) == []


def test_every_public_async_method_is_exposed_as_a_qualified_tool():
    names = {tool.name for tool in describe_tools(GmailTools, "google-gmail")}
    assert names == {
        "google-gmail__search_emails",
        "google-gmail__read_email",
        "google-gmail__create_email_draft",
    }


def test_tool_schemas_carry_the_docstring_arg_descriptions():
    """The Google-style ``Args:`` block is what the model actually reads — an undescribed parameter
    is a parameter it guesses at."""
    tools_by_name = {tool.name: tool for tool in describe_tools(GmailTools, "google-gmail")}
    draft = tools_by_name["google-gmail__create_email_draft"]
    assert draft.parameters["properties"]["to"] == {
        "title": "To",
        "type": "array",
        "items": {"type": "string"},
        "description": "Recipient email addresses.",
    }
    assert draft.parameters["required"] == ["to", "subject", "body"]


# --- search_emails --------------------------------------------------------------------------------


async def test_search_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(side_effect=httpx.ConnectError("boom"))
        result = await tools.search_emails(query="from:booking.com")
    assert result == [{"error": UNREACHABLE}]


async def test_search_401_asks_the_user_to_reconnect(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(return_value=httpx.Response(401))
        result = await tools.search_emails(query="from:booking.com")
    assert result == [{"error": REAUTH}]


async def test_search_403_is_also_a_reconnect_not_a_mystery(tools):
    """A live grant narrowed at the provider comes back 403 `insufficientPermissions`, and the
    user's route out of it is the same Connect button as an expired one."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(return_value=httpx.Response(403))
        result = await tools.search_emails(query="from:booking.com")
    assert result == [{"error": REAUTH}]


async def test_search_with_no_hits_returns_an_empty_list(tools):
    """Gmail omits `messages` entirely rather than sending an empty array — an empty result must
    not become a KeyError, and must not read as an error either."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(return_value=httpx.Response(200, json={"resultSizeEstimate": 0}))
        result = await tools.search_emails(query="from:nobody@example.com")
    assert result == []


async def test_search_returns_summary_rows_from_per_message_metadata(tools):
    """The list endpoint returns bare ids; the From/Subject/Date the model needs cost one metadata
    call each. The summary row is the join of the two."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(return_value=httpx.Response(200, json={"messages": [{"id": "m1"}, {"id": "m2"}]}))
        respx_mock.get(f"{MESSAGES}/m1").mock(
            return_value=httpx.Response(200, json=_metadata("m1", "noreply@booking.com", "Your booking", "WAW-LIS"))
        )
        respx_mock.get(f"{MESSAGES}/m2").mock(
            return_value=httpx.Response(200, json=_metadata("m2", "lot@lot.pl", "Check-in open"))
        )
        result = await tools.search_emails(query="flight", max_results=2)

    assert [row["id"] for row in result] == ["m1", "m2"]
    assert result[0]["from"] == "noreply@booking.com"
    assert result[0]["subject"] == "Your booking"
    assert result[0]["snippet"] == "WAW-LIS"
    assert result[1]["date"] == "Tue, 01 Sep 2026 10:00:00 +0200"


async def test_search_asks_for_only_the_headers_it_renders(tools):
    """`format=metadata` returns nothing but the headers named in the request, so the row's shape
    and the request's `metadataHeaders` have to agree."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(return_value=httpx.Response(200, json={"messages": [{"id": "m1"}]}))
        route = respx_mock.get(f"{MESSAGES}/m1").mock(
            return_value=httpx.Response(200, json=_metadata("m1", "a@b.c", "s"))
        )
        await tools.search_emails(query="flight")
    params = route.calls[0].request.url.params
    assert params["format"] == "metadata"
    assert set(params.get_list("metadataHeaders")) == {"From", "Subject", "Date"}


async def test_search_drops_one_unreadable_hit_and_keeps_the_rest(tools):
    """A message deleted between the list and the fetch must cost that row, not the whole search."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(MESSAGES).mock(
            return_value=httpx.Response(200, json={"messages": [{"id": "gone"}, {"id": "m2"}]})
        )
        respx_mock.get(f"{MESSAGES}/gone").mock(return_value=httpx.Response(404))
        respx_mock.get(f"{MESSAGES}/m2").mock(
            return_value=httpx.Response(200, json=_metadata("m2", "lot@lot.pl", "Check-in open"))
        )
        result = await tools.search_emails(query="flight", max_results=2)
    assert [row["id"] for row in result] == ["m2"]


async def test_search_clamps_an_oversized_max_results(tools):
    """Each hit costs an API call, so the model asking for 500 must not become 500 round trips."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(MESSAGES).mock(return_value=httpx.Response(200, json={"messages": []}))
        await tools.search_emails(query="flight", max_results=500)
    assert route.calls[0].request.url.params["maxResults"] == "10"


async def test_search_clamps_a_zero_or_negative_max_results(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(MESSAGES).mock(return_value=httpx.Response(200, json={"messages": []}))
        await tools.search_emails(query="flight", max_results=0)
    assert route.calls[0].request.url.params["maxResults"] == "1"


# --- read_email -----------------------------------------------------------------------------------


async def test_read_email_decodes_a_nested_plain_text_part(tools):
    """Real mail nests: multipart/alternative inside multipart/mixed. Looking one level down finds
    nothing and reports an empty message that is in fact perfectly readable."""
    payload = {
        "mimeType": "multipart/mixed",
        "headers": [{"name": "Subject", "value": "Your booking"}, {"name": "From", "value": "b@c.d"}],
        "parts": [
            {
                "mimeType": "multipart/alternative",
                "parts": [
                    {"mimeType": "text/html", "body": {"data": _b64("<p>ignored</p>")}},
                    {"mimeType": "text/plain", "body": {"data": _b64("Flight LO123 confirmed")}},
                ],
            }
        ],
    }
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{MESSAGES}/m1").mock(return_value=httpx.Response(200, json={"id": "m1", "payload": payload}))
        result = await tools.read_email(message_id="m1")
    assert "Flight LO123 confirmed" in result
    assert "Subject: Your booking" in result
    assert "ignored" not in result


async def test_read_email_falls_back_to_the_snippet_for_html_only_mail(tools):
    payload = {"mimeType": "text/html", "body": {"data": _b64("<p>hi</p>")}, "headers": []}
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{MESSAGES}/m1").mock(
            return_value=httpx.Response(200, json={"id": "m1", "snippet": "Gate B12", "payload": payload})
        )
        result = await tools.read_email(message_id="m1")
    assert "Gate B12" in result


async def test_read_email_truncates_a_very_long_body(tools):
    payload = {"mimeType": "text/plain", "body": {"data": _b64("x" * 10_000)}, "headers": []}
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{MESSAGES}/m1").mock(return_value=httpx.Response(200, json={"id": "m1", "payload": payload}))
        result = await tools.read_email(message_id="m1")
    assert "truncated" in result
    assert len(result) < 5_000


async def test_read_email_survives_an_undecodable_body(tools):
    """A body we cannot decode is a body the tool reports as absent — never an exception that
    would kill the turn."""
    payload = {"mimeType": "text/plain", "body": {"data": "!!!not base64!!!"}, "headers": []}
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{MESSAGES}/m1").mock(return_value=httpx.Response(200, json={"id": "m1", "payload": payload}))
        result = await tools.read_email(message_id="m1")
    assert "no readable text body" in result


async def test_read_email_quotes_the_message_id_in_the_path(tools):
    """A hallucinated id containing a '/' must not reshape the request path."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(url__regex=rf"{MESSAGES}/.*").mock(
            return_value=httpx.Response(200, json={"id": "x", "payload": {}})
        )
        await tools.read_email(message_id="weird/id with space")
    raw_path = route.calls[0].request.url.raw_path.decode()
    assert raw_path.startswith("/gmail/v1/users/me/messages/weird%2Fid%20with%20space")


async def test_read_email_404_is_an_actionable_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{MESSAGES}/m1").mock(return_value=httpx.Response(404))
        result = await tools.read_email(message_id="m1")
    assert result == "That message no longer exists in the mailbox — it may have been deleted."


async def test_read_email_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{MESSAGES}/m1").mock(side_effect=httpx.TimeoutException("boom"))
        result = await tools.read_email(message_id="m1")
    assert result == UNREACHABLE


# --- create_email_draft ---------------------------------------------------------------------------


async def test_create_draft_posts_a_valid_rfc2822_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.post(DRAFTS).mock(return_value=httpx.Response(200, json={"id": "d1"}))
        result = await tools.create_email_draft(
            to=["ala@example.com", "bob@example.com"], subject="Lisbon itinerary", body="Day 1: arrive."
        )

    raw = json.loads(route.calls[0].request.content)["message"]["raw"]
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert parsed["To"] == "ala@example.com, bob@example.com"
    assert parsed["Subject"] == "Lisbon itinerary"
    assert "Day 1: arrive." in parsed.get_payload(decode=True).decode()
    assert "d1" in result
    assert "not been sent" in result


async def test_create_draft_round_trips_a_non_ascii_body(tools):
    """A Polish street name in the body must not raise on encode — `set_content` picks the charset
    and transfer encoding, which is the whole reason the message is built with EmailMessage."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.post(DRAFTS).mock(return_value=httpx.Response(200, json={"id": "d1"}))
        await tools.create_email_draft(to=["ala@example.com"], subject="Plan", body="Zbiórka na Świętokrzyskiej")

    raw = json.loads(route.calls[0].request.content)["message"]["raw"]
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert "Świętokrzyskiej" in parsed.get_payload(decode=True).decode("utf-8")


async def test_create_draft_with_no_recipient_never_calls_the_api(tools):
    """A model that passes an empty list gets a question back, not a 400 from Google."""
    with respx.mock(assert_all_called=False) as respx_mock:
        route = respx_mock.post(DRAFTS)
        result = await tools.create_email_draft(to=["", "  "], subject="Plan", body="…")
    assert not route.called
    assert "No recipient" in result


async def test_create_draft_401_asks_the_user_to_reconnect(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(DRAFTS).mock(return_value=httpx.Response(401))
        result = await tools.create_email_draft(to=["ala@example.com"], subject="Plan", body="…")
    assert result == REAUTH


async def test_create_draft_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(DRAFTS).mock(side_effect=httpx.ConnectError("boom"))
        result = await tools.create_email_draft(to=["ala@example.com"], subject="Plan", body="…")
    assert result == UNREACHABLE
