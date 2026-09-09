import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from ag_ui.core import RunAgentInput
from ag_ui.core.types import UserMessage
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import (
    ChatContext,
    ChunkedContent,
    ChunkedContentResponse,
    ErrorContent,
    ErrorResponse,
    LiveUpdateType,
)
from rb2.adapters.ragbits import RagbitsChatAdapter
from rb2.core.adapter import TurnContext
from rb2.core.principal import Principal


@pytest.fixture
def ctx() -> TurnContext:
    return TurnContext(
        "tenant",
        "conversation",
        RunAgentInput(
            thread_id="conversation",
            run_id="run",
            state={},
            messages=[UserMessage(id="user", content="question")],
            tools=[],
            context=[],
            forwarded_props={"session_id": "forged-session"},
        ),
        principal=Principal("owner", "tenant", email="owner@example.com", application_session_id="session-canary"),
    )


@pytest.mark.asyncio
async def test_native_snapshot_keeps_response_types_and_ids_without_credentials(ctx: TurnContext) -> None:
    class Native(ChatInterface):
        async def chat(self, message: str, history: list, context: ChatContext) -> AsyncGenerator[Any, None]:
            reference = self.create_reference(title="original", content="source")
            yield self.create_text_response("discarded")
            yield reference
            reference.content.title = "mutated after delivery"
            yield self.create_live_update("step", LiveUpdateType.START, "tool")
            yield self.create_state_update({"pending": "private-state"})
            yield self.create_clear_message_response()
            yield self.create_text_response("final")

    adapter = RagbitsChatAdapter(Native(), capture_legacy_record=True)
    events = [event.model_dump(by_alias=True) async for event in adapter.stream(ctx)]
    record = ctx.extras["ragbits_chat"]["legacy_record"]
    assert record["complete"] is True
    assert record["version"] == 2
    assert record["expected_events"] == len(events)
    assert all(frame["mapped"] for frame in record["frames"])
    text_frame = record["frames"][0]
    assert [event["type"] for event in events[text_frame["start"] : text_frame["end"]]] == [
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
    ]
    assert record["message"] == "question"
    assert record["response"] == "final"
    starts = [event["messageId"] for event in events if event["type"] == "TEXT_MESSAGE_START"]
    assert record["initial_message_id"] == starts[0]
    assert record["message_id"] == starts[-1]
    assert record["message_id"] != record["initial_message_id"]
    assert [response["type"] for response in record["extra_responses"]] == ["reference", "live_update", "clear_message"]
    assert record["extra_responses"][0]["content"]["title"] == "original"
    assert "private-state" not in str(record)
    assert "session-canary" not in str(record)
    assert "forged-session" not in str(record)
    assert record["context"]["user"]["user_id"] == "owner"
    assert "export" not in ctx.extras["ragbits_chat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "exception", "cancel"])
async def test_native_snapshot_survives_failures_and_marks_incomplete_streams(ctx: TurnContext, failure: str) -> None:
    class Failing(ChatInterface):
        async def chat(self, message: str, history: list, context: ChatContext) -> AsyncGenerator[Any, None]:
            yield self.create_text_response("prefix")
            if failure == "error":
                yield ErrorResponse(content=ErrorContent(message="failure"))
            elif failure == "exception":
                raise RuntimeError("failure")
            else:
                raise asyncio.CancelledError

    adapter = RagbitsChatAdapter(Failing(), capture_legacy_record=True)
    if failure == "error":
        events = [event async for event in adapter.stream(ctx)]
        assert events[-1].type == "RUN_ERROR"
    else:
        with pytest.raises(RuntimeError if failure == "exception" else asyncio.CancelledError):
            _ = [event async for event in adapter.stream(ctx)]
    record = ctx.extras["ragbits_chat"]["legacy_record"]
    assert record["complete"] is (failure == "error")
    assert record["response"] == "prefix"
    assert "export" not in ctx.extras["ragbits_chat"]


@pytest.mark.asyncio
async def test_native_snapshot_identifies_refused_and_unfinished_artifacts(ctx: TurnContext) -> None:
    class PartialFiles(ChatInterface):
        async def chat(self, message: str, history: list, context: ChatContext) -> AsyncGenerator[Any, None]:
            for identifier, total in (("unfinished", 2), ("refused", 0)):
                yield ChunkedContentResponse(
                    content=ChunkedContent(
                        id=identifier,
                        content_type="file",
                        chunk_index=0,
                        total_chunks=total,
                        mime_type="text/plain",
                        data="YQ==",
                    )
                )

    adapter = RagbitsChatAdapter(PartialFiles(), capture_legacy_record=True)
    _ = [event async for event in adapter.stream(ctx)]
    record = ctx.extras["ragbits_chat"]["legacy_record"]
    assert record["unfinished_chunk_ids"] == ["unfinished"]
    assert record["refused_chunk_ids"] == ["refused"]
    assert record["refused_chunk_ids_truncated"] is False


@pytest.mark.asyncio
async def test_native_response_span_stops_at_generated_event_when_closed_during_mapping(ctx: TurnContext) -> None:
    class Interrupted(ChatInterface):
        async def chat(self, message: str, history: list, context: ChatContext) -> AsyncGenerator[Any, None]:
            yield self.create_text_response("not-yet-delivered")

    stream = RagbitsChatAdapter(Interrupted(), capture_legacy_record=True).stream(ctx)
    assert (await anext(stream)).type == "RUN_STARTED"
    assert (await anext(stream)).type == "TEXT_MESSAGE_START"
    await stream.aclose()
    record = ctx.extras["ragbits_chat"]["legacy_record"]
    assert record["complete"] is False
    assert record["expected_events"] == 2
    assert record["frames"] == [{"type": "text", "extra_index": None, "start": 1, "end": 2, "mapped": False}]
