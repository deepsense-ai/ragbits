from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import LiveUpdateType, TextContent, TextResponse
from rb2.adapters.ragbits.chat_interface import ChatResponseMapper


def test_mapper_uses_supplied_ids_for_progress_and_replacement_text() -> None:
    ids = iter(["plan", "progress", "replacement"])
    mapper = ChatResponseMapper("original", id_factory=lambda: next(ids))
    events = list(mapper.map(ChatInterface.create_live_update("step", LiveUpdateType.START, "tool")))
    events.extend(mapper.map(ChatInterface.create_clear_message_response()))
    events.extend(mapper.map(TextResponse(content=TextContent(text="reply"))))
    events.extend(mapper.finish())
    wire = [event.model_dump(by_alias=True) for event in events]
    assert wire[0]["messageId"] == "progress"
    assert [event["messageId"] for event in wire if event["type"] == "TEXT_MESSAGE_START"] == ["replacement"]
