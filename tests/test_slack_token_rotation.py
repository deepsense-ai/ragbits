"""The Slack connection's user token rotates (ADR 0177): an expiring token is refreshed lazily under
a per-person lock and the rotated pair persisted; two turns at once refresh it once; a refresh Slack
refuses for good forgets the grant, a passing failure keeps it."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from rb2.connections.store import ConnectionGrantStore
from rb2.slack import SlackAccountLink
from rb2.slack.web_api import SLACK_API_URL

CLIENT = {"client_id": "slack-client-id", "client_secret": "slack-client-secret"}
REFRESH_URL = f"{SLACK_API_URL}/oauth.v2.access"


@pytest.fixture
def link() -> SlackAccountLink:
    return SlackAccountLink(**CLIENT)


@pytest.fixture
def store(db_conn) -> ConnectionGrantStore:
    return ConnectionGrantStore(db_conn)


@pytest.fixture
def scope_key(link) -> str:
    return link.scope_key_for(user_id=f"acct_{uuid.uuid4().hex[:8]}", tenant_id="acme")


def _seed(store, scope_key, link, *, expires_in_s: float, refresh_token: str = "xoxe-1-old") -> None:
    asyncio.run(
        store.upsert_grant(
            scope_key=scope_key,
            connection_id="slack",
            credential_data={
                "team_id": "T1",
                "slack_user_id": "U1",
                "access_token": "xoxe.xoxp-old",
                "refresh_token": refresh_token,
                "scopes": list(link.user_scopes),
            },
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in_s),
        )
    )


async def _resolve(link, store, scope_key) -> str | None:
    grant = await store.get_grant(scope_key, "slack")
    return await link.resolve(grant, store=store, scope_key=scope_key, connection_id="slack")


def _rotated(token: str = "xoxe.xoxp-new", refresh: str = "xoxe-1-new") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "ok": True,
            "access_token": token,
            "refresh_token": refresh,
            "expires_in": 43200,
            "token_type": "user",
            "scope": ",".join(SlackAccountLink(**CLIENT).user_scopes),
        },
    )


def test_a_fresh_token_is_handed_out_without_calling_slack(link, store, scope_key):
    _seed(store, scope_key, link, expires_in_s=3600)
    with respx.mock(assert_all_called=False) as mock:
        refresh = mock.post(REFRESH_URL).mock(return_value=_rotated())
        assert asyncio.run(_resolve(link, store, scope_key)) == "xoxe.xoxp-old"
    assert not refresh.called


def test_a_token_inside_the_buffer_is_rotated_and_the_new_pair_persisted(link, store, scope_key):
    _seed(store, scope_key, link, expires_in_s=30)
    with respx.mock() as mock:
        refresh = mock.post(REFRESH_URL).mock(return_value=_rotated())
        assert asyncio.run(_resolve(link, store, scope_key)) == "xoxe.xoxp-new"
    form = dict(httpx.QueryParams(refresh.calls.last.request.content.decode()))
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "xoxe-1-old"
    grant = asyncio.run(store.get_grant(scope_key, "slack"))
    assert grant.credential_data["access_token"] == "xoxe.xoxp-new"
    assert grant.credential_data["refresh_token"] == "xoxe-1-new"
    assert grant.credential_data["slack_user_id"] == "U1"
    assert grant.expires_at > datetime.now(timezone.utc) + timedelta(hours=11)


def test_two_turns_on_an_expired_token_rotate_it_once(link, store, scope_key):
    _seed(store, scope_key, link, expires_in_s=-10)

    async def slow_rotation(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return _rotated()

    async def both() -> list[str | None]:
        return await asyncio.gather(_resolve(link, store, scope_key), _resolve(link, store, scope_key))

    with respx.mock() as mock:
        refresh = mock.post(REFRESH_URL).mock(side_effect=slow_rotation)
        assert asyncio.run(both()) == ["xoxe.xoxp-new", "xoxe.xoxp-new"]
    assert refresh.call_count == 1


@pytest.mark.parametrize("error", ["invalid_refresh_token", "token_revoked", "invalid_auth"])
def test_a_refresh_slack_refuses_for_good_forgets_the_grant(link, store, scope_key, error):
    _seed(store, scope_key, link, expires_in_s=-10)
    with respx.mock() as mock:
        mock.post(REFRESH_URL).mock(return_value=httpx.Response(200, json={"ok": False, "error": error}))
        assert asyncio.run(_resolve(link, store, scope_key)) is None
    assert asyncio.run(store.get_grant(scope_key, "slack")) is None


def test_a_passing_refresh_failure_keeps_the_grant_and_the_still_valid_token(link, store, scope_key):
    _seed(store, scope_key, link, expires_in_s=30)
    with respx.mock() as mock:
        mock.post(REFRESH_URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "5"}))
        assert asyncio.run(_resolve(link, store, scope_key)) == "xoxe.xoxp-old"
    assert asyncio.run(store.get_grant(scope_key, "slack")).credential_data["refresh_token"] == "xoxe-1-old"


def test_a_grant_short_of_newly_declared_scopes_is_not_handed_out(store, scope_key):
    narrow = SlackAccountLink(**CLIENT, user_scopes=["search:read"])
    _seed(store, scope_key, narrow, expires_in_s=3600)
    wider = SlackAccountLink(**CLIENT, user_scopes=["search:read", "channels:history"])
    assert asyncio.run(_resolve(wider, store, scope_key)) is None
    assert asyncio.run(_resolve(narrow, store, scope_key)) == "xoxe.xoxp-old"


def test_user_scopes_always_carry_what_the_link_needs_and_refuse_a_joined_string():
    assert SlackAccountLink(**CLIENT, user_scopes=["search:read"]).user_scopes == (
        "users:read",
        "users:read.email",
        "search:read",
    )
    with pytest.raises(TypeError):
        SlackAccountLink(**CLIENT, user_scopes="search:read,channels:history")
    with pytest.raises(ValueError, match="single Slack scope"):
        SlackAccountLink(**CLIENT, user_scopes=["search:read,channels:history"])
