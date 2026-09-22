"""Artifacts core (ADR 0011): the sink → ragbits.artifact drain, and inbound dehydration.

No database: a fake blob store stands in for PostgresBlobStore, so these exercise the pure
serve-layer logic all three adapters and the app reduce through.
"""

from __future__ import annotations

import asyncio
import base64

import pytest
from ag_ui.core import RunAgentInput
from rb2.core import artifacts
from rb2.core.adapter import TurnContext
from rb2.core.artifacts import (
    ArtifactSink,
    UploadLimits,
    attachment_parts,
    dehydrate_attachments,
    drain_artifacts,
    emit_artifact,
    reject_attachments,
    replayed_attachment_parts,
    reset_artifact_sink,
    set_artifact_sink,
)


class FakeBlobStore:
    def __init__(self) -> None:
        self.puts: list[tuple[bytes, str, str]] = []

    def put(self, data: bytes, media_type: str, *, tenant_id: str) -> str:
        self.puts.append((data, media_type, tenant_id))
        return f"blob://{len(self.puts)}"

    def get(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]:  # pragma: no cover - unused here
        raise KeyError(ref)


def _run_input(messages: list[dict]) -> RunAgentInput:
    return RunAgentInput.model_validate(
        {
            "threadId": "t",
            "runId": "r",
            "state": {},
            "messages": messages,
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }
    )


def _drain(ctx: TurnContext) -> list:
    async def collect() -> list:
        return [event async for event in drain_artifacts(ctx)]

    return asyncio.run(collect())


def test_emit_artifact_outside_a_turn_is_a_noop():
    # No sink installed: emit must not raise and there is nothing to drain.
    emit_artifact("orphan.txt", b"x", "text/plain")
    ctx = TurnContext(tenant_id="tnt", conversation_id="c", run_input=_run_input([]), blob_store=FakeBlobStore())
    assert _drain(ctx) == []


def test_emit_then_drain_stores_blob_and_emits_event():
    blobs = FakeBlobStore()
    ctx = TurnContext(tenant_id="tnt", conversation_id="c", run_input=_run_input([]), blob_store=blobs)
    token = set_artifact_sink(ArtifactSink())
    try:
        emit_artifact("report.md", b"# hi", "text/markdown")
        events = _drain(ctx)
    finally:
        reset_artifact_sink(token)

    assert blobs.puts == [(b"# hi", "text/markdown", "tnt")]
    assert len(events) == 1
    event = events[0]
    assert event.name == "ragbits.artifact"
    assert event.value["name"] == "report.md"
    assert event.value["mimeType"] == "text/markdown"
    assert event.value["url"] == "/blobs/1"
    # The stored ref is recorded for the turn's conversation_blobs links — what authorizes
    # the owner's later GET /blobs download.
    assert ctx.blob_refs == ["blob://1"]


def test_drain_without_blob_store_inlines_a_data_uri():
    ctx = TurnContext(tenant_id="tnt", conversation_id="c", run_input=_run_input([]), blob_store=None)
    token = set_artifact_sink(ArtifactSink())
    try:
        emit_artifact("a.txt", b"hello", "text/plain")
        events = _drain(ctx)
    finally:
        reset_artifact_sink(token)
    assert events[0].value["url"] == "data:text/plain;base64,aGVsbG8="


def _user(content) -> dict:
    return {"id": "m", "role": "user", "content": content}


def test_reject_attachments_flags_data_sources_over_the_per_part_limit():
    big = base64.b64encode(b"x" * 5000).decode()
    parts = attachment_parts(
        _run_input(
            [
                _user(
                    [
                        {"type": "text", "text": "t"},
                        {
                            "type": "document",
                            "source": {"type": "data", "value": big, "mimeType": "text/plain"},
                            "metadata": {"name": "big.txt"},
                        },
                    ]
                )
            ]
        )
    )
    rejection = reject_attachments(parts, UploadLimits(max_bytes=1000))
    assert rejection is not None
    message, code = rejection
    assert code == "attachment_too_large"
    assert "big.txt" in message

    assert reject_attachments(parts, UploadLimits(max_bytes=1_000_000)) is None
    assert reject_attachments(parts) is None  # core's default cap is far above 5 KB
    assert reject_attachments([]) is None


def _parts(*specs: tuple[str, str]) -> list:
    """Attachment parts from ``(type, mimeType)`` pairs, each carrying five bytes of data."""
    payload = base64.b64encode(b"BYTES").decode()
    return attachment_parts(
        _run_input(
            [
                _user(
                    [
                        {"type": kind, "source": {"type": "data", "value": payload, "mimeType": mime}}
                        for kind, mime in specs
                    ]
                )
            ]
        )
    )


def test_reject_attachments_applies_the_applications_limits():
    """The application narrows core's caps (ADR 0102): a count it set, a type list it set — the same
    values the composer reads, so what the browser refuses and what the gate refuses agree."""
    limits = UploadLimits(max_count=1, allowed_mime_types=("image/png", "application/pdf"))

    assert reject_attachments(_parts(("image", "image/png")), limits) is None

    rejection = reject_attachments(_parts(("image", "image/png"), ("image", "image/png")), limits)
    assert rejection is not None and rejection[1] == "too_many_attachments"
    assert "at most 1 " in rejection[0]

    rejection = reject_attachments(_parts(("document", "text/plain")), limits)
    assert rejection is not None and rejection[1] == "attachment_type_not_allowed"
    assert "text/plain" in rejection[0]

    # the list applies to a url source's declared type as well
    linked = attachment_parts(
        _run_input(
            [_user([{"type": "image", "source": {"type": "url", "value": "https://x/a.gif", "mimeType": "image/gif"}}])]
        )
    )
    rejection = reject_attachments(linked, limits)
    assert rejection is not None and rejection[1] == "attachment_type_not_allowed"


def test_reject_attachments_applies_the_applications_total_cap():
    # Each test part carries five bytes, and the gate measures exactly five: its 8-character base64
    # ends in one `=`, which the size read off the length has to discount.
    limits = UploadLimits(max_bytes=4, max_total_bytes=10)

    rejection = reject_attachments(_parts(("image", "image/png")), limits)
    assert rejection is not None and rejection[1] == "attachment_too_large"

    limits = UploadLimits(max_bytes=5, max_total_bytes=5)
    assert reject_attachments(_parts(("image", "image/png")), limits) is None
    rejection = reject_attachments(_parts(("image", "image/png"), ("image", "image/png")), limits)
    assert rejection is not None and rejection[1] == "attachments_too_large"


def test_a_file_of_exactly_the_published_cap_is_admitted():
    """The composer checks `File.size` against the `max_bytes` the server publishes, so the gate has
    to measure the same number: base64 pads to a multiple of three bytes, and reading the size off
    the length alone refused a file the browser had just admitted at the limit — for every length
    that is not a multiple of three, with both prefixed and bare payloads."""
    for size in (2, 3, 4, 5, 3000, 3001, 3002):
        raw = base64.b64encode(b"x" * size).decode()
        for value in (raw, f"data:application/octet-stream;base64,{raw}"):
            part = {"type": "document", "source": {"type": "data", "value": value, "mimeType": "text/plain"}}
            parts = attachment_parts(_run_input([_user([part])]))
            assert reject_attachments(parts, UploadLimits(max_bytes=size, max_total_bytes=size)) is None, size
            refusal = reject_attachments(parts, UploadLimits(max_bytes=size - 1, max_total_bytes=size))
            assert refusal is not None and refusal[1] == "attachment_too_large", size


def test_upload_limits_default_to_cores_caps_and_validate():
    limits = UploadLimits()
    assert (limits.max_bytes, limits.max_count, limits.max_total_bytes, limits.allowed_mime_types) == (
        artifacts.MAX_ATTACHMENT_BYTES,
        artifacts.MAX_ATTACHMENT_COUNT,
        artifacts.MAX_TOTAL_ATTACHMENT_BYTES,
        None,
    )
    assert UploadLimits(allowed_mime_types=["image/png"]).allowed_mime_types == ("image/png",)
    assert UploadLimits(max_bytes=2, max_total_bytes=2).to_payload() == {
        "max_bytes": 2,
        "max_count": artifacts.MAX_ATTACHMENT_COUNT,
        "max_total_bytes": 2,
        "allowed_mime_types": None,
    }
    with pytest.raises(ValueError, match="positive integer"):
        UploadLimits(max_bytes=0)
    with pytest.raises(ValueError, match="positive integer"):
        UploadLimits(max_count=True)
    with pytest.raises(ValueError, match="below max_bytes"):
        UploadLimits(max_bytes=10, max_total_bytes=5)
    with pytest.raises(ValueError, match="at least one type"):
        UploadLimits(allowed_mime_types=())
    with pytest.raises(ValueError, match="not one string"):
        UploadLimits(allowed_mime_types="image/png")


def test_replayed_attachment_parts_read_the_newest_user_message():
    """A resume's tail is the assistant's summary; the file the rerun answers about sits on the
    newest user message, and an older one is not this turn's input."""
    png = {"type": "image", "source": {"type": "data", "value": "QllURVM=", "mimeType": "image/png"}}
    replay = [
        _user([{"type": "text", "text": "send it"}, png]),
        {"id": "a", "role": "assistant", "content": "Approve?"},
    ]

    assert attachment_parts(_run_input(replay)) == []
    assert [p.type for p in replayed_attachment_parts(_run_input(replay))] == ["image"]
    # plain text on the newest user message: nothing was attached, whatever came before
    stale = [_user([png]), {"id": "u2", "role": "user", "content": "and now?"}, replay[1]]
    assert replayed_attachment_parts(_run_input(stale)) == []
    # on a fresh turn both walks agree
    fresh = [_user([{"type": "text", "text": "look"}, png])]
    assert replayed_attachment_parts(_run_input(fresh)) == attachment_parts(_run_input(fresh))


def test_reject_attachments_refuses_inline_shaped_url_sources():
    """A url source is a reference; a data: URI (of any size) or an overlong value is inline content
    dodging the size caps on data sources — it must never reach the event log."""

    def _url_parts(value: str) -> list:
        source = {"type": "url", "value": value, "mimeType": "image/png"}
        return attachment_parts(_run_input([_user([{"type": "image", "source": source}])]))

    rejection = reject_attachments(_url_parts("data:image/png;base64," + "A" * 40))
    assert rejection is not None and rejection[1] == "attachment_invalid"
    # Case/whitespace games don't sneak one past.
    assert reject_attachments(_url_parts("  DATA:image/png;base64,AAAA")) is not None
    rejection = reject_attachments(_url_parts("https://x/" + "y" * 3000))
    assert rejection is not None and rejection[1] == "attachment_invalid"
    # A real URL is fine and is never size-checked as bytes.
    assert reject_attachments(_url_parts("https://x/y.png")) is None


def test_reject_attachments_caps_count_and_aggregate_size():
    b64 = base64.b64encode(b"x" * 600).decode()
    source = {"type": "data", "value": b64, "mimeType": "text/plain"}
    parts = attachment_parts(_run_input([_user([{"type": "document", "source": source} for _ in range(3)])]))

    rejection = reject_attachments(parts, UploadLimits(max_count=2))
    assert rejection is not None and rejection[1] == "too_many_attachments"

    # Each part is under the per-part cap, but together they exceed the message budget.
    rejection = reject_attachments(parts, UploadLimits(max_count=10, max_bytes=1000, max_total_bytes=1500))
    assert rejection is not None and rejection[1] == "attachments_too_large"


def test_attachment_parts_only_for_trailing_user_with_list_content():
    b64 = base64.b64encode(b"PNGDATA").decode()
    parts = [
        {"type": "text", "text": "look at this"},
        {"type": "image", "source": {"type": "data", "value": b64, "mimeType": "image/png"}},
    ]
    assert len(attachment_parts(_run_input([_user(parts)]))) == 1
    # Plain-text trailing message → no attachments.
    assert attachment_parts(_run_input([_user("just text")])) == []
    # A trailing assistant message means the run carries no new input (ADR 0005).
    assert attachment_parts(_run_input([_user(parts), {"id": "a", "role": "assistant", "content": "hi"}])) == []


def test_dehydrate_attachments_stores_bytes_and_returns_refs():
    blobs = FakeBlobStore()
    b64 = base64.b64encode(b"filebytes").decode()
    parts = attachment_parts(
        _run_input(
            [
                _user(
                    [
                        {"type": "text", "text": "notes"},
                        {
                            "type": "document",
                            "source": {"type": "data", "value": b64, "mimeType": "text/markdown"},
                            "metadata": {"name": "notes.md"},
                        },
                        {
                            "type": "image",
                            "source": {"type": "url", "value": "https://x/y.png", "mimeType": "image/png"},
                        },
                    ]
                )
            ]
        )
    )
    refs, stored = dehydrate_attachments(parts, blobs, "tnt")

    assert blobs.puts == [(b"filebytes", "text/markdown", "tnt")]
    assert refs[0] == {"name": "notes.md", "mimeType": "text/markdown", "url": "/blobs/1", "kind": "document"}
    # A url source is recorded as-is, not stored as a blob — so it contributes no stored ref.
    assert refs[1]["url"] == "https://x/y.png"
    assert refs[1]["kind"] == "image"
    assert stored == ["blob://1"]


def test_dehydrate_attachments_drops_blob_shaped_url_sources():
    """A url source pointing at the blob store is a forgery attempt (a legit client uploads via
    data sources and never re-sends attachments) — it must not enter the event log, where it
    would read as a server-written ref."""
    sha = "ab" * 32
    sources = [
        {"type": "url", "value": f"/blobs/{sha}", "mimeType": "image/png"},
        {"type": "url", "value": f"blob://{sha}", "mimeType": "image/png"},
        {"type": "url", "value": "https://x/ok.png", "mimeType": "image/png"},
    ]
    parts = attachment_parts(_run_input([_user([{"type": "image", "source": source} for source in sources])]))
    refs, stored = dehydrate_attachments(parts, FakeBlobStore(), "tnt")
    assert [r["url"] for r in refs] == ["https://x/ok.png"]
    assert stored == []


def test_dehydrate_attachments_drops_inline_shaped_url_sources():
    """Defense in depth behind reject_attachments: a data:-URI or overlong url source that somehow
    reaches dehydration is skipped, never recorded into the event log."""
    sources = [
        {"type": "url", "value": "data:image/png;base64," + "A" * 40, "mimeType": "image/png"},
        {"type": "url", "value": "https://x/" + "y" * 3000, "mimeType": "image/png"},
        {"type": "url", "value": "https://x/ok.png", "mimeType": "image/png"},
    ]
    parts = attachment_parts(_run_input([_user([{"type": "image", "source": source} for source in sources])]))
    refs, stored = dehydrate_attachments(parts, FakeBlobStore(), "tnt")
    assert [r["url"] for r in refs] == ["https://x/ok.png"]
    assert stored == []
