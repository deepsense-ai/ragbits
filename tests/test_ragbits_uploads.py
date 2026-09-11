"""Uploaded files → ragbits v1 message content (ADR 0011, ADR 0005).

The ragbits sibling of ``test_adapter_multimodal_input``, plus the two adapter-level facts that
translation alone does not prove: an upload has to reach the agent's *history* (v1's
``run_streaming`` takes a ``str``, so it cannot ride the input) and it has to land in the journal
exactly once, cut against what was stored rather than against what the agent ran on.
"""

from __future__ import annotations

import base64
import json

import pytest
from ag_ui.core import RunAgentInput
from rb2.adapters.ragbits import RagbitsAgentAdapter
from rb2.adapters.ragbits.uploads import attachments_message, content_parts, context_attachments, upload_files
from rb2.core.adapter import TurnContext

from .test_serve_ragbits_adapter import _handle, _StubAgent, _usage

B64 = base64.b64encode(b"BYTES").decode()


def _run_input(content) -> RunAgentInput:
    return RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": None,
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


# --- translation ------------------------------------------------------------------------------


def test_no_attachments_means_no_message():
    assert content_parts(_run_input("hi")) == []
    assert attachments_message(_run_input("hi")) is None


def test_data_sources_become_base64_data_uris():
    parts = content_parts(
        _run_input([{"type": "text", "text": "look"}, {"type": "image", "source": _data("image/png")}])
    )

    assert parts == [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{B64}"}}]


def test_url_sources_are_passed_through_verbatim():
    parts = content_parts(_run_input([{"type": "image", "source": _url("https://example.test/i.png", "image/png")}]))

    assert parts == [{"type": "image_url", "image_url": {"url": "https://example.test/i.png"}}]


def test_documents_ride_the_same_content_part():
    """``image_url`` is the only binary part the OpenAI-shaped schema defines, and it is how vision
    models are fed PDFs — a document the provider cannot read fails visibly at the provider."""
    parts = content_parts(_run_input([{"type": "document", "source": _data("application/pdf")}]))

    assert parts[0]["image_url"]["url"].startswith("data:application/pdf;base64,")


def test_unsupported_part_types_are_dropped_with_a_warning(caplog):
    with caplog.at_level("WARNING", logger="serve"):
        parts = content_parts(_run_input([{"type": "audio", "source": _data("audio/mpeg")}]))

    assert parts == []
    assert "unsupported ragbits input part" in caplog.text


def test_the_message_is_one_user_turn_carrying_every_part():
    message = attachments_message(
        _run_input(
            [
                {"type": "text", "text": "look"},
                {"type": "image", "source": _data("image/png")},
                {"type": "image", "source": _data("image/jpeg")},
            ]
        )
    )

    assert message["role"] == "user"
    assert len(message["content"]) == 2


# --- upload_handler files ------------------------------------------------------------------------


async def test_upload_files_carry_the_decoded_bytes_and_mime():
    (upload,) = upload_files(
        _run_input([{"type": "document", "source": _data("application/pdf"), "metadata": {"name": "spec.pdf"}}])
    )

    assert upload.filename == "spec.pdf"
    assert upload.content_type == "application/pdf"
    assert await upload.read() == b"BYTES"


def test_url_sourced_attachments_have_no_bytes_to_hand_a_handler():
    assert (
        upload_files(_run_input([{"type": "image", "source": _url("https://example.test/i.png", "image/png")}])) == []
    )


def test_undecodable_content_refuses_the_turn():
    """The request gate (``reject_attachments``) already refuses a data source that is not base64;
    this is the adapter's own backstop for input that reached it another way. Skipping the file
    while the history translation still forwarded its raw text was the hole."""
    with pytest.raises(ValueError, match="could not be decoded"):
        upload_files(_run_input([{"type": "document", "source": _data("text/plain") | {"value": "%%not-base64%%"}}]))


def test_upload_files_walk_back_on_a_resume():
    """The handler must see a resumed file too — it is the same input the rerun answers about."""
    assert upload_files(_resume_replay()) == []  # the tail is the assistant's summary
    (upload,) = upload_files(_resume_replay(), resuming=True)
    assert upload.content_type == "application/pdf"


def test_a_resumed_undecodable_attachment_is_refused_like_any_other(caplog):
    """An undecodable data source is now one of the things the gate refuses. On a resume the history
    delivery's verdict is repair-or-drop (the turn is already streaming); the context delivery, which
    owes the interface validated bytes for every file, refuses the turn instead."""
    run_input = _resume_replay()
    run_input.messages[0].content[0].source.value = "%%not-base64%%"

    with caplog.at_level("WARNING"):
        assert upload_files(run_input, resuming=True) == []
        assert content_parts(run_input, resuming=True) == []
    assert "dropping resumed attachments" in caplog.text
    with pytest.raises(ValueError, match="not valid base64"):
        context_attachments(run_input, resuming=True)


# --- delivery on the context (ADR 0101) — the shape, url and resume cases are in
# test_ragbits_context_uploads.py; these are the edges around them.


def test_a_data_uri_source_is_reduced_to_bare_base64_on_the_context():
    """v1's browser sent bare base64; a ``data:`` URI riding a data source is unwrapped so the
    app's decoder sees what it always saw."""
    source = {"type": "data", "value": f"data:image/png;base64,{B64}", "mimeType": "image/png"}

    (entry,) = context_attachments(_run_input([{"type": "image", "source": source}]))

    assert entry["base64"] == B64


def test_no_attachments_means_an_empty_context_list():
    assert context_attachments(_run_input("plain text")) == []
    assert context_attachments(_run_input([{"type": "text", "text": "only text"}])) == []


def test_an_unsupported_part_refuses_the_turn_on_the_context():
    """Off the context an audio part is dropped with a warning (there is no v1 shape for it); on the
    context the interface expects validated bytes for every file it is told about, so it refuses."""
    with pytest.raises(ValueError, match="not supported"):
        context_attachments(_run_input([{"type": "audio", "source": _data("audio/wav")}]))


def test_the_context_and_the_history_walk_back_the_same_way_on_a_resume():
    run_input = _resume_replay()

    assert context_attachments(run_input) == []  # the tail is the assistant's summary
    (entry,) = context_attachments(run_input, resuming=True)
    (part,) = content_parts(run_input, resuming=True)
    assert entry["mime_type"] == "application/pdf"
    assert part["image_url"]["url"] == f"data:application/pdf;base64,{entry['base64']}"


# --- the adapter --------------------------------------------------------------------------------


async def test_an_upload_reaches_the_agents_history_and_the_journal_exactly_once():
    """v1's ``run_streaming`` takes a ``str``, so the attachment cannot ride the turn's input — it
    is appended to the history as its own user message instead."""
    prior = [{"role": "user", "content": "earlier"}]
    run_input = _run_input([{"type": "text", "text": "what is this?"}, {"type": "image", "source": _data("image/png")}])
    uploads_message = {
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{B64}"}}],
    }
    final = [
        *prior,
        uploads_message,
        {"role": "user", "content": "what is this?"},
        {"role": "assistant", "content": "a cat"},
    ]
    agent = _StubAgent(_handle(["a cat"], final, _usage()))

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input, memory=json.dumps(prior).encode())
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    # the agent sees the file
    assert agent.seen_history[-1] == uploads_message
    # ...and the text still rides the input, which is the only shape v1 accepts
    assert agent.seen_input == "what is this?"
    # the journal delta is cut against STORED memory, so the uploads message is in it exactly once
    (entry,) = ctx.memory_outcome.entries
    assert json.loads(entry) == final[len(prior) :]


async def _collect(adapter, ctx) -> list:
    return [event async for event in adapter.stream(ctx)]


# --- the synthesized filename is client-supplied ------------------------------------------------
#
# ragbits builds the UploadFile itself out of run input, where v1 got one from Starlette's multipart
# parser. A v1 `upload_handler` treats `filename` as a real filename — a path to write, an index
# key — so a name the client chose must not still be a path by the time it gets there.


@pytest.mark.parametrize(
    "name",
    [
        "../../../../etc/cron.d/pwned",
        "/etc/passwd",
        "..",
        ".",
        "",
        "C:\\windows\\system32\\evil.dll",
        "dir/sub/report.pdf",
        "report\x00.pdf",
        "a\x1fb.pdf",
        "\x7f",
        "x" * 300,
        "中" * 300,  # 300 chars, 900 bytes — a character cap would let this through
        "   ",
    ],
)
def test_a_hostile_attachment_name_never_reaches_the_handler_as_a_path(name):
    (upload,) = upload_files(
        _run_input([{"type": "document", "source": _data("application/pdf"), "metadata": {"name": name}}])
    )

    assert "/" not in upload.filename
    assert "\\" not in upload.filename
    assert upload.filename not in ("", ".", "..")
    # a NUL truncates in the C-level file APIs an upload_handler eventually reaches, so the handler
    # would create `report` while every log line said `report\x00.pdf`
    assert not any(ord(c) < 0x20 or ord(c) == 0x7F for c in upload.filename)
    # The ext4/NTFS limit counts BYTES. 255 characters of CJK is 765 of them, so a character cap
    # passes this name straight through to a handler that cannot write it.
    assert len(upload.filename.encode("utf-8")) <= 255


def test_a_long_multibyte_name_is_capped_in_bytes_without_splitting_a_character():
    """A byte slice through UTF-8 lands mid-sequence; the remainder is dropped, never left as a
    partial codepoint or a replacement character."""
    (upload,) = upload_files(
        _run_input([{"type": "document", "source": _data("application/pdf"), "metadata": {"name": "中" * 300}}])
    )

    assert len(upload.filename.encode("utf-8")) <= 255
    assert set(upload.filename) == {"中"}  # no "�", no truncated byte
    assert upload.filename == "中" * 85  # 255 // 3


def test_a_whitespace_only_name_falls_through_to_the_positional_one():
    """`"   "` survives every reduction — a path parse keeps it, it is not "", "." or ".." — and
    would reach a handler as a filename made of spaces."""
    (upload,) = upload_files(
        _run_input([{"type": "document", "source": _data("application/pdf"), "metadata": {"name": "  \t "}}])
    )

    assert upload.filename == "upload-0"


def test_a_name_with_a_control_character_keeps_the_rest_of_itself():
    """Stripped, not discarded — the user still gets a recognisable file, which is the same
    reduce-don't-reject rule the path separators above follow."""
    (upload,) = upload_files(
        _run_input([{"type": "document", "source": _data("application/pdf"), "metadata": {"name": "report\x00.pdf"}}])
    )

    assert upload.filename == "report.pdf"


def test_a_traversal_name_keeps_its_own_last_segment():
    """Reduced, not rejected: the file is still handed over, under a name that is only a name."""
    (upload,) = upload_files(
        _run_input(
            [{"type": "document", "source": _data("application/pdf"), "metadata": {"name": "../../reports/q3.pdf"}}]
        )
    )

    assert upload.filename == "q3.pdf"


# --- a confirmation resume ----------------------------------------------------------------------
#
# The interrupted turn stored no memory (`_discard_memory`), and the client replays the whole
# conversation — which ends with v1's assistant confirmation summary, not the user's message. So the
# attachment sat neither at the tail nor in the history, and the approved rerun answered about a file
# it could no longer see. The question text already walked backwards for exactly this reason.


def _resume_replay() -> RunAgentInput:
    """A replay shaped like a real resume: the user's message with its file, then the assistant's
    confirmation summary trailing it."""
    return RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": None,
            "messages": [
                {"id": "u1", "role": "user", "content": [{"type": "document", "source": _data("application/pdf")}]},
                {"id": "a1", "role": "assistant", "content": "I need your approval to read that file."},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )


def test_a_resume_recovers_the_attachment_from_the_replayed_user_message():
    run_input = _resume_replay()

    assert content_parts(run_input) == []  # the tail is the assistant's summary — nothing there
    parts = content_parts(run_input, resuming=True)
    assert len(parts) == 1
    assert parts[0]["image_url"]["url"].startswith("data:application/pdf;base64,")


def test_a_resume_whose_newest_user_message_is_plain_text_recovers_nothing():
    """Walking back must stop at the newest user message, not hunt through the whole conversation
    for any file ever sent — an older attachment is not this turn's input."""
    run_input = RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": None,
            "messages": [
                {"id": "u1", "role": "user", "content": [{"type": "document", "source": _data("application/pdf")}]},
                {"id": "u2", "role": "user", "content": "and what about this?"},
                {"id": "a1", "role": "assistant", "content": "I need your approval."},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )

    assert content_parts(run_input, resuming=True) == []


def test_a_fresh_turn_still_reads_only_the_tail():
    """`resuming=False` must not change: on a normal turn the trailing message IS the new input, and
    looking back would re-attach a file the user sent several turns ago to every turn after it."""
    stale = RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": None,
            "messages": [
                {"id": "u1", "role": "user", "content": [{"type": "document", "source": _data("application/pdf")}]},
                {"id": "u2", "role": "user", "content": "unrelated follow-up"},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )

    assert content_parts(stale) == []


# --- resume-path caps -------------------------------------------------------------------------
#
# The request path's backstop (`rb2.core.artifacts.reject_attachments`) judges the trailing
# message of a fresh turn; a resume run's attachments come out of client-replayed history, which
# that gate never sees. The backward walk re-judges them before anything is inlined into the model
# request or the memory journal — otherwise a fabricated resume was the one path around every
# upload cap.


def _resume_with_parts(parts: list[dict]) -> RunAgentInput:
    return RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": None,
            "messages": [
                {"id": "u1", "role": "user", "content": parts},
                {"id": "a1", "role": "assistant", "content": "I need your approval to read that."},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )


def test_a_resumed_attachment_over_the_size_cap_is_dropped_not_inlined(caplog):
    from rb2.core.artifacts import MAX_ATTACHMENT_BYTES

    oversized = "A" * (((MAX_ATTACHMENT_BYTES + 1024) * 4) // 3 + 4)
    run_input = _resume_with_parts(
        [{"type": "image", "source": {"type": "data", "value": oversized, "mimeType": "image/png"}}]
    )

    with caplog.at_level("WARNING"):
        assert content_parts(run_input, resuming=True) == []
    assert "dropping resumed attachments" in caplog.text


def test_a_resumed_inline_url_source_is_dropped(caplog):
    """A `url` source carrying inline data is the cap-evasion shape `reject_attachments` refuses on
    the request path; replaying it in a resume must not be the way around."""
    run_input = _resume_with_parts(
        [{"type": "image", "source": {"type": "url", "value": f"data:image/png;base64,{B64}", "mimeType": "image/png"}}]
    )

    with caplog.at_level("WARNING"):
        assert content_parts(run_input, resuming=True) == []
    assert "dropping resumed attachments" in caplog.text


def test_too_many_resumed_attachments_are_dropped(caplog):
    from rb2.core.artifacts import MAX_ATTACHMENT_COUNT

    run_input = _resume_with_parts(
        [{"type": "image", "source": _data("image/png")} for _ in range(MAX_ATTACHMENT_COUNT + 1)]
    )

    with caplog.at_level("WARNING"):
        assert content_parts(run_input, resuming=True) == []
    assert "dropping resumed attachments" in caplog.text


def test_a_resumed_attachment_within_the_caps_still_rides():
    """The gate refuses abuse, not the feature: the legitimate resume replay keeps its file."""
    run_input = _resume_with_parts([{"type": "document", "source": _data("application/pdf")}])

    parts = content_parts(run_input, resuming=True)
    assert len(parts) == 1
    assert parts[0]["image_url"]["url"].startswith("data:application/pdf;base64,")
