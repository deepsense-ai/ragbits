"""The agent's Slack tools (ADR 0177): built per turn from the person's user token by the Slack
connection, answering the model in compact text and turning Slack's refusals into sentences.

Slack's Web API is mocked at the HTTP layer; ``users.info`` answers for whichever id is asked."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
import respx
from rb2.connections import connections, resolve_connected_tools
from rb2.connections.store import ConnectionGrantStore
from rb2.core.registration import UserContext
from rb2.slack import SlackUserTools, declare_connection
from rb2.slack.web_api import SLACK_API_URL

TOKEN = "xoxe.xoxp-the-person"
NAMES = {"U0ALICE01": ("alice", "Alice"), "U0BOB0001": ("bob", "Bob")}


def _users_info(request: httpx.Request) -> httpx.Response:
    user_id = dict(httpx.QueryParams(request.content.decode()))["user"]
    if user_id not in NAMES:
        return httpx.Response(200, json={"ok": False, "error": "user_not_found"})
    handle, display = NAMES[user_id]
    return httpx.Response(
        200, json={"ok": True, "user": {"id": user_id, "name": handle, "profile": {"display_name": display}}}
    )


def _ok(**payload) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, **payload})


def _refused(error: str, **extra) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": error, **extra})


CONVERSATIONS = [
    {"id": "C0GENERAL1", "name": "general", "is_private": False, "num_members": 12, "topic": {"value": "All hands"}},
    {"id": "G0SECRET01", "name": "secret", "is_private": True, "num_members": 3},
    {"id": "D0BOBDM001", "is_im": True, "user": "U0BOB0001"},
    {"id": "G0MPIM0001", "name": "mpdm-alice--bob-1", "is_mpim": True},
]


@pytest.fixture
def slack():
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{SLACK_API_URL}/users.info").mock(side_effect=_users_info)
        mock.post(f"{SLACK_API_URL}/users.conversations").mock(return_value=_ok(channels=CONVERSATIONS))
        yield mock


def _tools() -> SlackUserTools:
    return SlackUserTools(TOKEN)


def test_search_messages_renders_mentions_authors_and_links(slack):
    slack.post(f"{SLACK_API_URL}/search.messages").mock(
        return_value=_ok(
            messages={
                "matches": [
                    {
                        "ts": "1767225600.000100",
                        "user": "U0ALICE01",
                        "text": "ask <@U0BOB0001> about <https://example.com|the doc>",
                        "channel": {"id": "C0GENERAL1", "name": "general"},
                        "permalink": "https://acme.slack.com/archives/C0GENERAL1/p1767225600000100",
                    }
                ]
            }
        )
    )
    out = asyncio.run(_tools().search_messages("doc"))
    assert "#general — Alice: ask @Bob about the doc (https://example.com)" in out
    assert "link: https://acme.slack.com/archives/C0GENERAL1/p1767225600000100" in out
    request = slack.routes[-1].calls.last.request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in out


def test_a_missing_scope_is_said_with_the_scope_slack_names(slack):
    slack.post(f"{SLACK_API_URL}/search.messages").mock(return_value=_refused("missing_scope", needed="search:read"))
    out = asyncio.run(_tools().search_messages("doc"))
    assert "search:read" in out and "reconnect Slack" in out


def test_list_channels_names_channels_dms_and_group_dms(slack):
    out = asyncio.run(_tools().list_channels())
    assert "#general (public, 12 members, id C0GENERAL1) — All hands" in out
    assert "#secret (private" in out
    assert "@bob (id D0BOBDM001)" in out
    assert "@alice, @bob (id G0MPIM0001)" in out


def test_channel_members_resolves_the_name_and_names_the_members(slack):
    members = slack.post(f"{SLACK_API_URL}/conversations.members").mock(
        return_value=_ok(members=["U0BOB0001", "U0ALICE01"])
    )
    out = asyncio.run(_tools().channel_members("#general"))
    assert out.splitlines()[1:] == ["- Alice", "- Bob"]
    assert dict(httpx.QueryParams(members.calls.last.request.content.decode()))["channel"] == "C0GENERAL1"


def test_channel_messages_lists_oldest_first_with_thread_and_file_markers(slack):
    history = slack.post(f"{SLACK_API_URL}/conversations.history").mock(
        return_value=_ok(
            messages=[
                {
                    "ts": "1767312000.000200",
                    "user": "U0BOB0001",
                    "text": "notes attached",
                    "files": [{"id": "F0NOTES001", "name": "notes.md", "mimetype": "text/markdown"}],
                },
                {"ts": "1767225600.000100", "user": "U0ALICE01", "text": "kickoff", "reply_count": 2},
                {"ts": "1767225000.000000", "user": "U0ALICE01", "subtype": "channel_join", "text": "joined"},
            ]
        )
    )
    out = asyncio.run(_tools().channel_messages("@bob", "2026-01-01", "2026-01-02"))
    lines = out.splitlines()
    assert lines[1].endswith("Alice: kickoff  [thread: 2 replies, ts=1767225600.000100]")
    assert "Bob: notes attached" in lines[2] and "[file: notes.md (text/markdown) id=F0NOTES001]" in lines[3]
    assert "joined" not in out
    form = dict(httpx.QueryParams(history.calls.last.request.content.decode()))
    assert form["channel"] == "D0BOBDM001" and form["inclusive"] == "true"


def test_channel_messages_refuses_a_window_wider_than_a_month_without_calling_slack(slack):
    history = slack.post(f"{SLACK_API_URL}/conversations.history").mock(return_value=_ok(messages=[]))
    assert "at most 31" in asyncio.run(_tools().channel_messages("C0GENERAL1", "2026-01-01", "2026-03-01"))
    assert not history.called


def test_a_conversation_the_person_is_not_in_is_said_plainly(slack):
    slack.post(f"{SLACK_API_URL}/conversations.history").mock(return_value=_refused("not_in_channel"))
    out = asyncio.run(_tools().channel_messages("C0OTHER001", "2026-01-01", "2026-01-02"))
    assert "not a member" in out
    assert "is not among" in asyncio.run(_tools().channel_messages("#nowhere", "2026-01-01", "2026-01-02"))


def test_thread_replies_reads_the_thread(slack):
    slack.post(f"{SLACK_API_URL}/conversations.replies").mock(
        return_value=_ok(
            messages=[
                {"ts": "1767225600.000100", "user": "U0ALICE01", "text": "kickoff"},
                {
                    "ts": "1767225700.000100",
                    "user": "U0BOB0001",
                    "text": "on it",
                    "reactions": [{"name": "+1", "count": 2}],
                },
            ]
        )
    )
    out = asyncio.run(_tools().thread_replies("#general", "1767225600.000100"))
    assert out.splitlines()[0] == "Thread in #general (2 messages):"
    assert "Bob: on it  :+1: 2" in out


@pytest.mark.parametrize(
    ("link", "ts"),
    [
        ("https://acme.slack.com/archives/C0GENERAL1/p1767225600000100", "1767225600.000100"),
        (
            "https://acme.slack.com/archives/C0GENERAL1/p1767225700000100?thread_ts=1767225600.000100&cid=C0GENERAL1",
            "1767225600.000100",
        ),
    ],
)
def test_read_message_link_opens_the_thread_the_link_belongs_to(slack, link, ts):
    replies = slack.post(f"{SLACK_API_URL}/conversations.replies").mock(
        return_value=_ok(messages=[{"ts": ts, "user": "U0ALICE01", "text": "kickoff"}])
    )
    out = asyncio.run(_tools().read_message_link(link))
    assert "Thread in #general" in out and "Alice: kickoff" in out
    form = dict(httpx.QueryParams(replies.calls.last.request.content.decode()))
    assert (form["channel"], form["ts"]) == ("C0GENERAL1", ts)


def test_read_message_link_refuses_what_is_not_a_slack_link(slack):
    assert "not a Slack message link" in asyncio.run(_tools().read_message_link("https://example.com/archives/C1/p1"))


def test_find_users_by_name_and_by_address(slack):
    slack.post(f"{SLACK_API_URL}/users.list").mock(
        return_value=_ok(
            members=[
                {"id": "U0ALICE01", "name": "alice", "real_name": "Alice Liddell", "profile": {"title": "Engineer"}},
                {"id": "U0BOB0001", "name": "bob", "real_name": "Bob Builder", "profile": {}},
                {"id": "U0GONE001", "name": "alicia", "deleted": True},
            ]
        )
    )
    slack.post(f"{SLACK_API_URL}/users.lookupByEmail").mock(
        return_value=_ok(user={"id": "U0BOB0001", "name": "bob", "profile": {"email": "bob@acme.example"}})
    )
    by_name = asyncio.run(_tools().find_users("ali"))
    assert by_name.splitlines() == ["1 matches:", "- Alice Liddell · @alice · Engineer (id U0ALICE01)"]
    assert "bob@acme.example (id U0BOB0001)" in asyncio.run(_tools().find_users("bob@acme.example"))


def test_find_users_by_an_unknown_address_is_said_plainly(slack):
    slack.post(f"{SLACK_API_URL}/users.lookupByEmail").mock(return_value=_refused("users_not_found"))
    assert "no such user" in asyncio.run(_tools().find_users("nobody@acme.example"))


def test_read_file_returns_a_text_files_content(slack):
    slack.post(f"{SLACK_API_URL}/files.info").mock(
        return_value=_ok(
            file={
                "id": "F0NOTES001",
                "name": "notes.md",
                "mimetype": "text/markdown",
                "size": 12,
                "url_private_download": "https://files.slack.com/files-pri/T1-F0NOTES001/download/notes.md",
            }
        )
    )
    download = slack.get("https://files.slack.com/files-pri/T1-F0NOTES001/download/notes.md").mock(
        return_value=httpx.Response(200, content=b"# Notes\nship it", headers={"content-type": "text/markdown"})
    )
    out = asyncio.run(_tools().read_file("F0NOTES001"))
    assert out == "notes.md (text/markdown):\n# Notes\nship it"
    assert download.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


def test_read_file_declines_a_binary_and_explains_a_rate_limit(slack):
    info = slack.post(f"{SLACK_API_URL}/files.info")
    info.mock(return_value=_ok(file={"id": "F1", "name": "deck.pdf", "mimetype": "application/pdf", "size": 9}))
    assert "only text and code files" in asyncio.run(_tools().read_file("F1"))
    info.mock(return_value=httpx.Response(429, headers={"Retry-After": "30"}))
    assert "rate-limiting" in asyncio.run(_tools().read_file("F1")) and "30 seconds" in asyncio.run(
        _tools().read_file("F1")
    )


def test_the_connection_builds_the_tools_from_the_persons_token_and_only_when_connected(db_conn, slack):
    conns = connections()
    link = declare_connection(conns, client_id="c", client_secret="s", restricted=False)
    conns._db = db_conn
    user_id = f"acct_{uuid.uuid4().hex[:8]}"
    ctx = UserContext(tenant_id="acme", conversation_id="conv", user_id=user_id)

    assert asyncio.run(resolve_connected_tools(conns, ctx)) == []

    asyncio.run(
        ConnectionGrantStore(db_conn).upsert_grant(
            scope_key=link.scope_key_for(user_id=user_id, tenant_id="acme"),
            connection_id="slack",
            credential_data={"access_token": TOKEN, "refresh_token": None, "scopes": list(link.user_scopes)},
            expires_at=None,
        )
    )
    (connected,) = asyncio.run(resolve_connected_tools(conns, ctx))
    names = {spec.name for spec in connected.specs}
    assert names == {
        "slack__search_messages",
        "slack__list_channels",
        "slack__channel_members",
        "slack__channel_messages",
        "slack__thread_replies",
        "slack__read_message_link",
        "slack__find_users",
        "slack__read_file",
    }
    (listing,) = [spec for spec in connected.specs if spec.name == "slack__list_channels"]
    assert "#general" in asyncio.run(listing.handler())
    assert slack.routes[1].calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


def test_every_slack_tool_is_titled_and_claims_to_only_read():
    """Tool annotations (ADR 0241): a surface can list them by name and never needs to confirm one."""
    from rb2.core.tools import describe_tools

    described = describe_tools(SlackUserTools, "slack")

    assert all(tool.annotations.title for tool in described)
    assert {(tool.annotations.read_only, tool.annotations.destructive) for tool in described} == {(True, False)}
