import base64

import pytest
from ag_ui.core import AssistantMessage
from rb2.adapters.ragbits.uploads import context_attachments

from .test_ragbits_uploads import _run_input


@pytest.mark.parametrize(
    "mime,kind", [("image/png", "image"), ("application/pdf", "document"), ("text/plain", "document")]
)
@pytest.mark.parametrize("resuming", [False, True])
def test_context_uploads_preserve_bytes_mime_and_safe_name(mime: str, kind: str, resuming: bool) -> None:
    data = base64.b64encode(b"file bytes").decode()
    run = _run_input(
        [
            {
                "type": kind,
                "source": {"type": "data", "value": data, "mimeType": mime},
                "metadata": {"name": "../report.txt"},
            }
        ]
    )
    if resuming:
        run.messages.append(AssistantMessage(id="a", role="assistant", content="Confirm?"))
    assert context_attachments(run, resuming=resuming) == [
        {"filename": "report.txt", "mime_type": mime, "base64": data}
    ]


def test_context_uploads_refuse_url_sources() -> None:
    run = _run_input(
        [
            {
                "type": "document",
                "source": {"type": "url", "value": "https://example.test/file", "mimeType": "application/pdf"},
            }
        ]
    )
    with pytest.raises(ValueError, match="not supported"):
        context_attachments(run)


def test_context_uploads_refuse_oversized_confirmation_input() -> None:
    run = _run_input(
        [
            {
                "type": "document",
                "source": {"type": "data", "value": "a" * (15 * 1024 * 1024), "mimeType": "application/pdf"},
            }
        ]
    )
    run.messages.append(AssistantMessage(id="a", role="assistant", content="Confirm?"))
    with pytest.raises(ValueError, match="upload limit"):
        context_attachments(run, resuming=True)


async def test_context_document_is_supplied_once_and_retained_as_a_file_for_next_turn() -> None:
    import json

    from memory_helpers import memory_full
    from rb2.adapters.ragbits import RagbitsChatAdapter

    from .test_serve_ragbits_chat_adapter import Echo, _ctx

    adapter = RagbitsChatAdapter(interface=Echo(), attachments_in_context=True)
    ctx = _ctx()
    ctx.run_input = _run_input(
        [
            {"type": "text", "text": "read"},
            {"type": "document", "source": {"type": "data", "value": "cGRm", "mimeType": "application/pdf"}},
        ]
    )
    _ = [event async for event in adapter.stream(ctx)]
    history = json.loads(memory_full(ctx))
    assert history[0]["content"] == [{"type": "file", "file": {"file_data": "data:application/pdf;base64,cGRm"}}]
    assert len(history) == 3
    next_ctx = _ctx(memory=memory_full(ctx), text="continue")
    _ = [event async for event in adapter.stream(next_ctx)]
    assert json.loads(memory_full(next_ctx)).count(history[0]) == 1
