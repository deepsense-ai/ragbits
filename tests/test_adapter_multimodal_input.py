"""Per-adapter mapping of uploaded multimodal input to each SDK's native shape.

These are the hand-rolled builders the OpenAI and Claude adapters use (Pydantic AI maps multimodal
input natively, so it has no equivalent). Pure functions — no SDK run, no DB — exercising exactly the
translation that is otherwise only reachable through a live model call.
"""

from __future__ import annotations

import base64

from ag_ui.core import RunAgentInput
from rb2.adapters.claude.adapter import _anthropic_source, _content_blocks
from rb2.adapters.openai.adapter import _user_content

B64 = base64.b64encode(b"BYTES").decode()


def _run_input(content) -> RunAgentInput:
    return RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": {},
            "messages": [{"id": "m", "role": "user", "content": content}],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )


def _data(mime: str) -> dict:
    return {"type": "data", "value": B64, "mimeType": mime}


def _url(value: str, mime: str) -> dict:
    return {"type": "url", "value": value, "mimeType": mime}


# --- OpenAI Agents: input_text / input_image / input_file --------------------------------------


def test_openai_plain_text_when_no_attachments():
    assert _user_content(_run_input("hi"), "hi") == "hi"


def test_openai_image_and_document_data_sources():
    content = _user_content(
        _run_input(
            [
                {"type": "text", "text": "look"},
                {"type": "image", "source": _data("image/png")},
                {
                    "type": "document",
                    "source": _data("application/pdf"),
                    "metadata": {"name": "spec.pdf"},
                },
            ]
        ),
        "look",
    )
    assert content[0] == {"type": "input_text", "text": "look"}
    assert content[1] == {"type": "input_image", "image_url": f"data:image/png;base64,{B64}"}
    assert content[2] == {
        "type": "input_file",
        "filename": "spec.pdf",
        "file_data": f"data:application/pdf;base64,{B64}",
    }


def test_openai_url_sources_and_dropped_audio():
    content = _user_content(
        _run_input(
            [
                {"type": "text", "text": "x"},
                {"type": "image", "source": _url("https://x/y.png", "image/png")},
                {"type": "document", "source": _url("https://x/y.pdf", "application/pdf")},
                {"type": "audio", "source": _data("audio/mpeg")},
            ]
        ),
        "x",
    )
    assert {"type": "input_image", "image_url": "https://x/y.png"} in content
    assert {"type": "input_file", "file_url": "https://x/y.pdf"} in content
    # Audio has no Responses input part — dropped, so only text + the two above remain.
    assert len(content) == 3
    assert not any(part.get("type") == "input_audio" for part in content)


def test_openai_upload_only_omits_empty_text_part():
    # Composer permits an attachment with no text; the Responses API rejects an empty input_text
    # part, so the builder must drop it and lead with the file part.
    content = _user_content(
        _run_input([{"type": "text", "text": ""}, {"type": "image", "source": _data("image/png")}]),
        "",
    )
    assert content == [{"type": "input_image", "image_url": f"data:image/png;base64,{B64}"}]
    assert not any(part.get("type") == "input_text" for part in content)


# --- Claude Agent SDK: Anthropic content blocks ------------------------------------------------


def test_claude_plain_text_when_no_attachments():
    assert _content_blocks(_run_input("hi"), "hi") == "hi"


def test_claude_image_and_text_document_blocks():
    blocks = _content_blocks(
        _run_input(
            [
                {"type": "text", "text": "read"},
                {"type": "image", "source": _data("image/png")},
                {"type": "document", "source": _data("text/markdown")},
            ]
        ),
        "read",
    )
    assert blocks[0] == {"type": "text", "text": "read"}
    assert blocks[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": B64}}
    # A text document is inlined as a decoded text source, not base64.
    assert blocks[2] == {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "BYTES"}}


def test_claude_drops_unsupported_audio():
    blocks = _content_blocks(
        _run_input([{"type": "text", "text": "x"}, {"type": "audio", "source": _data("audio/mpeg")}]),
        "x",
    )
    assert blocks == [{"type": "text", "text": "x"}]


def test_claude_upload_only_omits_empty_text_block():
    # An upload-only turn must not carry an empty {"type": "text", "text": ""} block, which
    # Anthropic rejects; the document block leads instead.
    blocks = _content_blocks(
        _run_input([{"type": "text", "text": ""}, {"type": "document", "source": _data("application/pdf")}]),
        "",
    )
    assert blocks == [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": B64}}]
    assert not any(block.get("type") == "text" for block in blocks)


class _Source:
    def __init__(self, type_: str, value: str, mime_type: str) -> None:
        self.type = type_
        self.value = value
        self.mime_type = mime_type


def test_claude_anthropic_source_url_base64_and_text():
    assert _anthropic_source(_Source("url", "https://x/y", "image/png")) == {"type": "url", "url": "https://x/y"}
    assert _anthropic_source(_Source("data", B64, "image/png")) == {
        "type": "base64",
        "media_type": "image/png",
        "data": B64,
    }
    # A non-document image never becomes a text source, even for a text/* mime.
    assert _anthropic_source(_Source("data", B64, "text/plain"), allow_text=True) == {
        "type": "text",
        "media_type": "text/plain",
        "data": "BYTES",
    }


def test_function_input_helpers_use_only_current_attachments():
    from rb2.adapter import TurnContext, user_context_from
    from rb2.adapters.openai import build_input as openai_input
    from rb2.adapters.pydantic import build_input as pydantic_input

    payload = _run_input([{"type": "image", "source": {**_data("image/png"), "value": f"data:image/png;base64,{B64}"}}])
    turn = TurnContext(tenant_id="t", conversation_id="c", run_input=payload)
    context = user_context_from(turn)
    assert len(context.attachments) == 1
    assert openai_input("", context) == _user_content(payload, "")
    text, image = pydantic_input("look", context)
    assert text == "look" and image.data == b"BYTES"
    assert pydantic_input("", context) == [image]
    turn.run_input = payload.model_copy(update={"resume": [object()]})
    resumed = user_context_from(turn)
    assert not resumed.attachments
    assert pydantic_input("hi", resumed) == openai_input("hi", resumed) == "hi"
