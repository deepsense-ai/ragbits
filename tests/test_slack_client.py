"""The real Slack client's own reach (ADR 0178): a file is fetched with the bot token current at that
moment, only from Slack, and never past the size cap however large Slack said it was."""

from __future__ import annotations

import httpx
import pytest
from rb2.slack import SdkSlackClient
from rb2.slack.client import DownloadTooLarge


class CountingTokens:
    def __init__(self) -> None:
        self.n = 0

    async def token(self) -> str:
        self.n += 1
        return f"xoxb-{self.n}"


@pytest.fixture
def served(monkeypatch) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"x" * 100)

    real = httpx.AsyncClient

    def client(**kwargs) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return seen


async def test_a_download_carries_the_current_token(served: list[httpx.Request]) -> None:
    client = SdkSlackClient(CountingTokens())
    first = await client.download_file("https://files.slack.com/a", max_bytes=1000)
    await client.download_file("https://files.slack.com/b", max_bytes=1000)
    assert first.data == b"x" * 100 and first.status_code == 200
    assert [r.headers["authorization"] for r in served] == ["Bearer xoxb-1", "Bearer xoxb-2"]


async def test_a_download_stops_at_the_cap(served: list[httpx.Request]) -> None:
    with pytest.raises(DownloadTooLarge):
        await SdkSlackClient("xoxb").download_file("https://files.slack.com/a", max_bytes=10)


@pytest.mark.parametrize(
    "url", ["https://evil.example/f", "http://files.slack.com/f", "https://slack.com.evil.example/f"]
)
async def test_the_token_is_never_sent_anywhere_but_slack(served: list[httpx.Request], url: str) -> None:
    with pytest.raises(ValueError):
        await SdkSlackClient("xoxb").download_file(url, max_bytes=10)
    assert served == []
