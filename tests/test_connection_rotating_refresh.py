"""Refreshing a grant whose provider rotates refresh tokens, and the GitHub provider.

GitHub replaces the refresh token on every refresh: the old one is refused from then on. Two turns
arriving on one expired grant must still both get a working token, and the grant must keep the
newest refresh token rather than one the provider has already retired.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from rb2.connections import GITHUB, GOOGLE, OAuth2Resolver
from rb2.connections.store import ConnectionGrantStore

_GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
_CONNECTION = "github"


class RotatingProvider:
    """A token endpoint that accepts each refresh token once and answers like GitHub."""

    def __init__(self, first_refresh_token: str) -> None:
        self.live_refresh_token = first_refresh_token
        self.exchanges = 0
        self.accept_headers: list[str | None] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.accept_headers.append(request.headers.get("accept"))
        presented = parse_qs(request.content.decode())["refresh_token"][0]
        # Both turns present their token before either is answered, as two turns in flight do.
        await asyncio.sleep(0)
        if presented != self.live_refresh_token:
            return httpx.Response(200, json={"error": "bad_refresh_token"})
        self.exchanges += 1
        self.live_refresh_token = f"refresh-{self.exchanges + 1}"
        return httpx.Response(
            200,
            json={
                "access_token": f"access-{self.exchanges + 1}",
                "expires_in": 28800,
                "refresh_token": self.live_refresh_token,
                "refresh_token_expires_in": 15897600,
                "scope": "",
                "token_type": "bearer",
            },
        )


@pytest.fixture
def scope_key() -> str:
    return f"user-{uuid.uuid4().hex}"


@pytest.fixture
def resolver() -> OAuth2Resolver:
    return OAuth2Resolver(
        provider=GITHUB, scopes=[], client_id="client", client_secret="secret", redirect_uri="http://x/cb"
    )


async def _expired_grant(db_conn, scope_key: str) -> None:
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=scope_key,
        connection_id=_CONNECTION,
        credential_data={"access_token": "access-1", "refresh_token": "refresh-1", "scopes": []},
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )


async def _turn(db_conn, resolver: OAuth2Resolver, scope_key: str) -> str | None:
    store = ConnectionGrantStore(db_conn, refresh_only=True)
    grant = await store.get_grant(scope_key, _CONNECTION)
    await asyncio.sleep(0)
    return await resolver.resolve(grant, store=store, scope_key=scope_key, connection_id=_CONNECTION)


async def test_two_turns_refreshing_a_rotating_grant_both_get_the_new_token(db_conn, resolver, scope_key):
    await _expired_grant(db_conn, scope_key)
    provider = RotatingProvider("refresh-1")
    with respx.mock(assert_all_called=True) as mock:
        mock.post(_GITHUB_TOKEN_URL).mock(side_effect=provider)
        tokens = await asyncio.gather(*(_turn(db_conn, resolver, scope_key) for _ in range(2)))

    assert tokens == ["access-2", "access-2"]
    stored = await ConnectionGrantStore(db_conn).get_grant(scope_key, _CONNECTION)
    assert stored is not None
    assert stored.credential_data["refresh_token"] == provider.live_refresh_token


async def test_a_later_refresh_of_the_same_grant_does_not_overwrite_the_first(db_conn, scope_key):
    resolver = OAuth2Resolver(
        provider=GOOGLE, scopes=[], client_id="client", client_secret="secret", redirect_uri="http://x/cb"
    )
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=scope_key,
        connection_id=_CONNECTION,
        credential_data={"access_token": "access-1", "refresh_token": "refresh-1", "scopes": []},
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    issued = iter(["access-a", "access-b"])

    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": next(issued), "expires_in": 3600})

    first, second = (ConnectionGrantStore(db_conn, refresh_only=True) for _ in range(2))
    stale = await first.get_grant(scope_key, _CONNECTION)
    await second.get_grant(scope_key, _CONNECTION)
    with respx.mock as mock:
        mock.post("https://oauth2.googleapis.com/token").mock(side_effect=answer)
        winner = await resolver.resolve(stale, store=first, scope_key=scope_key, connection_id=_CONNECTION)
        loser = await resolver.resolve(stale, store=second, scope_key=scope_key, connection_id=_CONNECTION)

    assert (winner, loser) == ("access-a", "access-a")
    stored = await ConnectionGrantStore(db_conn).get_grant(scope_key, _CONNECTION)
    assert stored is not None
    assert stored.credential_data["access_token"] == "access-a"


async def test_a_refused_refresh_with_nothing_newer_answers_none_and_writes_nothing(db_conn, resolver, scope_key):
    await _expired_grant(db_conn, scope_key)
    provider = RotatingProvider("already-rotated-elsewhere")
    with respx.mock as mock:
        mock.post(_GITHUB_TOKEN_URL).mock(side_effect=provider)
        token = await _turn(db_conn, resolver, scope_key)

    assert token is None
    stored = await ConnectionGrantStore(db_conn).get_grant(scope_key, _CONNECTION)
    assert stored is not None
    assert stored.credential_data["refresh_token"] == "refresh-1"


async def test_github_token_requests_ask_for_json(db_conn, resolver, scope_key):
    await _expired_grant(db_conn, scope_key)
    provider = RotatingProvider("refresh-1")
    with respx.mock as mock:
        mock.post(_GITHUB_TOKEN_URL).mock(side_effect=provider)
        assert await _turn(db_conn, resolver, scope_key) == "access-2"

    assert provider.accept_headers == ["application/json"]


def test_github_authorize_url_carries_no_google_only_parameters(resolver: OAuth2Resolver) -> None:
    url, state = resolver._authorize_url("client", scopes=[], force_consent=True)

    query = parse_qs(urlsplit(url).query)
    assert set(query) == {"client_id", "redirect_uri", "response_type", "state"}
    assert query["state"] == [state]


def test_google_authorize_url_still_asks_for_offline_access_and_consent() -> None:
    google = OAuth2Resolver(
        provider=GOOGLE, scopes=["a"], client_id="client", client_secret="secret", redirect_uri="http://x/cb"
    )

    query = parse_qs(urlsplit(google._authorize_url("client", scopes=["a"], force_consent=True)[0]).query)

    assert (query["access_type"], query["prompt"], query["scope"]) == (["offline"], ["consent"], ["a"])
