"""The bot token (ADR 0178): a string or a provider asked on every call; the rotating provider
refreshes once per expiry under concurrency, writes compare-and-swap on the refresh token so two
instances never clobber each other, adopts the row a faster instance wrote, and encrypts what it
stores when given a key."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from rb2.slack import RotatingBotToken, SlackSettings, StaticToken, slack
from rb2.slack.client import RotatingWebClient
from rb2.slack.store import BOT_TOKENS
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse


class FakeSlackOAuth:
    """``oauth.v2.access`` as a refresh-token chain: each answer spends the refresh token it was
    given and issues the next one; a spent token is ``invalid_refresh_token``."""

    def __init__(self, first: str, *, lifetime_s: int = 43_200) -> None:
        self.live = first
        self.lifetime_s = lifetime_s
        self.calls: list[str] = []
        self.gate: asyncio.Event | None = None

    async def __call__(self, refresh_token: str) -> dict:
        self.calls.append(refresh_token)
        if self.gate is not None:
            await self.gate.wait()
        if refresh_token != self.live:
            raise SlackApiError("refused", {"ok": False, "error": "invalid_refresh_token"})
        n = len(self.calls)
        self.live = f"xoxe-{n}"
        return {"access_token": f"xoxb-{n}", "refresh_token": self.live, "expires_in": self.lifetime_s}


def _provider(oauth: FakeSlackOAuth, db, team: str, **kwargs) -> RotatingBotToken:
    provider = RotatingBotToken(
        client_id="cid", client_secret="secret", refresh_token="xoxe-0", refresher=oauth, **kwargs
    )
    provider.bind(db, team)
    return provider


@pytest.fixture
def team() -> str:
    return f"T-{uuid.uuid4().hex[:8]}"


async def test_a_string_is_a_static_token_and_a_provider_is_taken_as_it_is() -> None:
    assert await SlackSettings(signing_secret="s", bot_token="xoxb-1", team_id="T").tokens.token() == "xoxb-1"
    provider = StaticToken("xoxb-2")
    assert SlackSettings(signing_secret="s", bot_token=provider, team_id="T").tokens is provider


@pytest.mark.parametrize("missing", ["client_id", "client_secret", "refresh_token"])
def test_the_rotating_provider_names_what_is_missing(missing: str) -> None:
    settings = {"client_id": "c", "client_secret": "s", "refresh_token": "xoxe", missing: " "}
    with pytest.raises(ValueError, match=missing):
        RotatingBotToken(**settings)


async def test_the_first_call_refreshes_and_later_calls_reuse_the_token(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-0")
    provider = _provider(oauth, db_conn, team)
    assert await provider.token() == "xoxb-1"
    assert await provider.token() == "xoxb-1"
    assert oauth.calls == ["xoxe-0"]


async def test_concurrent_calls_refresh_once(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-0")
    oauth.gate = asyncio.Event()
    provider = _provider(oauth, db_conn, team)
    calls = [asyncio.ensure_future(provider.token()) for _ in range(5)]
    await asyncio.sleep(0.05)
    oauth.gate.set()
    assert set(await asyncio.gather(*calls)) == {"xoxb-1"}
    assert oauth.calls == ["xoxe-0"]


async def test_an_expiring_token_is_refreshed_with_the_rotated_refresh_token(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-0", lifetime_s=30)  # inside the 60 s buffer: always due
    provider = _provider(oauth, db_conn, team)
    assert await provider.token() == "xoxb-1"
    assert await provider.token() == "xoxb-2"
    assert oauth.calls == ["xoxe-0", "xoxe-1"]


async def test_an_instance_that_lost_the_race_adopts_the_winners_row(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-0")
    first, second = _provider(oauth, db_conn, team), _provider(oauth, db_conn, team)
    assert await first.token() == "xoxb-1"
    # Make both believe the token is due, as two instances would after the same expiry.
    with db_conn.write_sync(replicate=False) as view:
        row = view.get(BOT_TOKENS, (team,))
        view.put(BOT_TOKENS, (team,), {**row, "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    stale = await second._read()
    assert await first.token() == "xoxb-2"  # first rotates xoxe-1 → xoxe-2
    # The second instance refreshes from the row it read before: Slack refuses the spent token, and
    # the instance adopts the newer row instead of failing or clearing it.
    assert await second._refresh(stale) == "xoxb-2"
    with db_conn.read() as view:
        assert view.get(BOT_TOKENS, (team,))["refresh_token"] == "xoxe-2"


async def test_a_swap_against_a_moved_row_keeps_the_newer_row(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-0")
    provider = _provider(oauth, db_conn, team)
    await provider.token()
    current = await provider._read()
    stale = type(current)(access_token="xoxb-old", refresh_token="xoxe-old", expires_at=None, seed=current.seed)
    kept = await provider._swap("xoxe-not-the-stored-one", stale)
    assert kept == current


async def test_a_refused_refresh_token_names_the_fix(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-something-else")
    provider = _provider(oauth, db_conn, team)
    with pytest.raises(Exception, match="reinstall the app"):
        await provider.token()


async def test_stored_tokens_are_encrypted_with_a_key(db_conn, team: str) -> None:
    key = Fernet.generate_key().decode()
    provider = _provider(FakeSlackOAuth("xoxe-0"), db_conn, team, encryption_key=key)
    assert await provider.token() == "xoxb-1"
    with db_conn.read() as view:
        row = view.get(BOT_TOKENS, (team,))
    assert "xoxb-1" not in str(row) and "xoxe-1" not in str(row)


async def test_a_new_configured_refresh_token_reseeds_the_row(db_conn, team: str) -> None:
    oauth = FakeSlackOAuth("xoxe-0")
    await _provider(oauth, db_conn, team).token()
    oauth.live = "xoxe-reinstalled"
    reinstalled = RotatingBotToken(client_id="c", client_secret="s", refresh_token="xoxe-reinstalled", refresher=oauth)
    reinstalled.bind(db_conn, team)
    assert await reinstalled.token() == "xoxb-2"
    assert oauth.calls[-1] == "xoxe-reinstalled"


async def test_every_api_call_carries_the_providers_current_token(monkeypatch) -> None:
    seen: list[str] = []

    class Rotating:
        n = 0

        async def token(self) -> str:
            self.n += 1
            return f"xoxb-{self.n}"

    async def fake_api_call(self, api_method, **kwargs):
        seen.append(kwargs["headers"]["Authorization"])
        return AsyncSlackResponse(
            client=self,
            http_verb="POST",
            api_url=api_method,
            req_args={},
            data={"ok": True},
            headers={},
            status_code=200,
        )

    monkeypatch.setattr("slack_sdk.web.async_client.AsyncWebClient.api_call", fake_api_call)
    web = RotatingWebClient(Rotating())
    await web.api_call("auth.test")
    await web.api_call("auth.test")
    assert seen == ["Bearer xoxb-1", "Bearer xoxb-2"]


def test_slack_accepts_a_provider_for_the_bot_token() -> None:
    ext = slack(signing_secret="s", bot_token=StaticToken("xoxb"), team_id="T")
    assert ext.id == "slack"
