"""The real Slack client's own reach (ADR 0178): a file is fetched with the bot token current at that
moment, only from Slack, and never past the size cap however large Slack said it was."""

from __future__ import annotations

import httpx
import pytest
from rb2.slack import SdkSlackClient
from rb2.slack.client import DownloadTooLarge, SlackCallFailed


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


def _answering(monkeypatch, answer) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(answer), **kwargs))


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"cannot reach {request.url}")


@pytest.mark.parametrize("answer", [lambda request: httpx.Response(404), _unreachable])
async def test_a_failed_answer_through_a_response_url_never_names_it(monkeypatch, answer) -> None:
    url = "https://hooks.slack.com/actions/T1/123/secret-capability"
    _answering(monkeypatch, answer)
    with pytest.raises(SlackCallFailed) as raised:
        await SdkSlackClient("xoxb").respond(url, text="hi")
    assert "secret-capability" not in repr(raised.value)
    assert raised.value.__context__ is None or raised.value.__suppress_context__


async def test_a_posted_answer_never_unfurls_its_links() -> None:
    posted: list[dict] = []

    class Web:
        async def chat_postMessage(self, **kwargs):
            posted.append(kwargs)
            return {"ts": "1.0"}

    client = SdkSlackClient("xoxb")
    client._web = Web()  # type: ignore[assignment]
    await client.post_message(channel="C1", thread_ts="1.0", text="see https://example.com/?q=x")
    assert posted[0]["unfurl_links"] is False and posted[0]["unfurl_media"] is False


# --- the native agent experience --------------------------------------------------------------------


class RecordingWeb:
    """Stands in for the SDK client's ``api_call``: records the method and JSON, answers or refuses."""

    def __init__(self, answer: dict | None = None, error: str | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.answer, self.error = answer or {"ok": True}, error

    async def api_call(self, method: str, *, json: dict):
        from slack_sdk.errors import SlackApiError

        self.calls.append((method, json))
        if self.error:
            raise SlackApiError(self.error, {"ok": False, "error": self.error})
        return self.answer


def native(answer: dict | None = None, error: str | None = None) -> tuple[SdkSlackClient, RecordingWeb]:
    client = SdkSlackClient("xoxb")
    web = RecordingWeb(answer, error)
    client._web = web  # type: ignore[assignment]
    return client, web


async def test_the_session_status_is_set_with_its_title_and_initiator() -> None:
    from rb2.slack import AgentClient

    client, web = native({"ok": True, "status": "processing", "agent_status": "processing"})
    assert isinstance(client, AgentClient)
    reported = await client.set_session_status(
        channel="C1", thread_ts="1.0", status="processing", title="t" * 300, initiator_user_id="U1"
    )
    await client.rename_session(channel="C1", thread_ts="1.0", title="Bora Bora")
    assert reported == "processing"
    assert web.calls == [
        (
            "agents.sessions.setStatus",
            {
                "channel_id": "C1",
                "thread_ts": "1.0",
                "status": "processing",
                "title": "t" * 200,
                "initiator_user_id": "U1",
            },
        ),
        ("agents.sessions.rename", {"channel_id": "C1", "thread_ts": "1.0", "title": "Bora Bora"}),
    ]


async def test_a_chunk_stream_carries_typed_chunks_and_closes_into_a_session_status() -> None:
    from rb2.slack import BlocksChunk, MarkdownText, PlanUpdate, Source, TaskUpdate

    client, web = native({"ok": True, "ts": "9.0"})
    ts = await client.open_stream(
        channel="C1",
        thread_ts="1.0",
        recipient_team_id="T1",
        recipient_user_id="U1",
        chunks=[MarkdownText("Looking…"), PlanUpdate("Plan")],
        task_display_mode="plan",
    )
    await client.append_chunks(
        channel="C1",
        ts=ts,
        chunks=[TaskUpdate("t1", "Search", "complete", output="3 hits", sources=(Source("https://x.example", "x"),))],
    )
    await client.close_stream(
        channel="C1",
        ts=ts,
        chunks=[BlocksChunk(({"type": "divider"},))],
        blocks=[{"type": "context", "elements": []}],
        session_status="suspended",
    )
    (start, start_body), (_, append_body), (stop, stop_body) = web.calls
    assert (start, stop, ts) == ("chat.startStream", "chat.stopStream", "9.0")
    assert start_body["chunks"] == [
        {"type": "markdown_text", "text": "Looking…"},
        {"type": "plan_update", "title": "Plan"},
    ]
    assert start_body["task_display_mode"] == "plan" and start_body["recipient_user_id"] == "U1"
    assert append_body["chunks"] == [
        {
            "type": "task_update",
            "id": "t1",
            "title": "Search",
            "status": "complete",
            "output": "3 hits",
            "sources": [{"type": "url", "url": "https://x.example", "text": "x"}],
        }
    ]
    assert stop_body == {
        "channel": "C1",
        "ts": "9.0",
        "chunks": [{"type": "blocks", "blocks": [{"type": "divider"}]}],
        "blocks": [{"type": "context", "elements": []}],
        "session_status": "suspended",
    }


async def test_a_markdown_stream_closes_with_its_text_and_status() -> None:
    client, web = native()
    await client.close_stream(channel="C1", ts="9.0", text="done", session_status="active")
    assert web.calls == [
        ("chat.stopStream", {"channel": "C1", "ts": "9.0", "markdown_text": "done", "session_status": "active"})
    ]


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        ("feature_disabled", "SlackApiUnsupported"),
        ("unknown_method", "SlackApiUnsupported"),
        ("missing_scope", "SlackApiUnsupported"),
        ("message_not_in_streaming_state", "StreamNotOpen"),
        ("not_authorized", "SlackCallFailed"),
        ("ratelimited", "SlackCallFailed"),
    ],
)
async def test_a_refusal_is_sorted_into_not_offered_stream_closed_or_failed(error: str, raised: str) -> None:
    import rb2.slack

    client, _ = native(error=error)
    with pytest.raises(getattr(rb2.slack, raised)) as caught:
        await client.set_session_status(channel="C1", thread_ts="1.0", status="active")
    if raised != "SlackApiUnsupported":
        assert caught.value.error == error


async def test_a_missing_stop_subscription_warning_is_logged_once(caplog) -> None:
    client, _ = native({"ok": True, "warning": "missing_agent_session_stopped_event_subscription"})
    for _ in range(3):
        await client.set_session_status(channel="C1", thread_ts="1.0", status="processing")
    warned = [r for r in caplog.records if "missing_agent_session_stopped_event_subscription" in r.getMessage()]
    assert len(warned) == 1


async def test_suggested_prompts_need_no_thread_under_agent_view() -> None:
    from rb2.slack import SuggestedPrompt

    client, web = native()
    await client.set_suggested_prompts(channel="D1", prompts=[SuggestedPrompt("Plan", "Plan my week")], title="Try")
    assert web.calls == [
        (
            "assistant.threads.setSuggestedPrompts",
            {"channel_id": "D1", "prompts": [{"title": "Plan", "message": "Plan my week"}], "title": "Try"},
        )
    ]


def test_chunks_refuse_what_slack_would_refuse() -> None:
    from rb2.slack import BlocksChunk, Source, SuggestedPrompt, TaskUpdate

    with pytest.raises(ValueError):
        TaskUpdate("t", "x", "complete", sources=tuple(Source("https://x.example", "x") for _ in range(51)))
    with pytest.raises(ValueError):
        BlocksChunk(tuple({"type": "divider"} for _ in range(51)))
    with pytest.raises(ValueError):
        SuggestedPrompt(" ", "message")


async def test_chunks_already_in_slacks_json_pass_through() -> None:
    from rb2.slack import MarkdownText

    client, web = native()
    await client.append_chunks(
        channel="C1", ts="9.0", chunks=[{"type": "markdown_text", "text": "a"}, MarkdownText("b")]
    )
    assert web.calls[0][1]["chunks"] == [{"type": "markdown_text", "text": "a"}, {"type": "markdown_text", "text": "b"}]


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        ("channel_type_not_supported", "SlackApiUnsupported"),
        ("invalid_chunks", "SlackApiUnsupported"),
        ("missing_scope", "SlackApiUnsupported"),
        ("ratelimited", "SlackCallFailed"),
        ("invalid_auth", "SlackCallFailed"),
        ("not_in_channel", "SlackCallFailed"),
    ],
)
async def test_a_stream_that_will_not_open_is_a_fallback_only_when_none_is_offered(error: str, raised: str) -> None:
    """Opening a stream: a channel type without streams falls back to the next mode; a rate limit
    or an auth failure is a failure, not a missing feature — on both the chunk and the Markdown path."""
    import rb2.slack
    from slack_sdk.errors import SlackApiError

    client, _ = native(error=error)
    with pytest.raises(getattr(rb2.slack, raised)):
        await client.open_stream(channel="C1", thread_ts="1.0", recipient_team_id="T", recipient_user_id="U", chunks=[])

    class Legacy:
        async def chat_startStream(self, **_kwargs):
            raise SlackApiError(error, {"ok": False, "error": error})

    legacy = SdkSlackClient("xoxb")
    legacy._web = Legacy()  # type: ignore[assignment]
    with pytest.raises(getattr(rb2.slack, raised)):
        await legacy.start_stream(channel="C1", thread_ts="1.0", recipient_team_id="T", recipient_user_id="U", text="x")


@pytest.mark.parametrize("error", ["message_not_in_streaming_state", "stopped_by_user"])
async def test_a_markdown_stream_slack_finalised_is_said_so(error: str) -> None:
    from rb2.slack import StreamNotOpen
    from slack_sdk.errors import SlackApiError

    class Legacy:
        async def chat_appendStream(self, **_kwargs):
            raise SlackApiError(error, {"ok": False, "error": error})

        chat_stopStream = chat_appendStream

    client = SdkSlackClient("xoxb")
    client._web = Legacy()  # type: ignore[assignment]
    with pytest.raises(StreamNotOpen):
        await client.append_stream(channel="C1", ts="9.0", text="x")
    with pytest.raises(StreamNotOpen):
        await client.stop_stream(channel="C1", ts="9.0", text="x")
