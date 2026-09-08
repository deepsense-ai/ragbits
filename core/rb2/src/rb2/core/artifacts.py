"""Artifacts — files that flow in and out of an agent turn.

**Outbound** (agent → user): an agent tool calls :func:`emit_artifact` while it runs. The bytes are
collected in a per-turn :class:`ArtifactSink` (held in a ``ContextVar`` the adapter sets around the
run), then — right before ``RUN_FINISHED`` — persisted to the tenant's blob store and streamed as a
``ragbits.artifact`` CUSTOM event by :func:`drain_artifacts`. AG-UI multimodal content is input-only,
so a produced file has no native protocol shape and earns the ``ragbits.artifact`` name
(ADR 0001, ADR 0011; generalizing the ``ragbits.image`` precedent).

**Inbound** (user → agent): an uploaded file rides *native* AG-UI multimodal content on the trailing
user message (ADR 0011: anything the protocol carries natively rides the protocol; ADR 0005:
only the trailing message is new input). :func:`attachment_parts` pulls those parts off the run
input; :func:`dehydrate_attachments` stores their bytes as tenant-scoped blobs and returns lean
``{name, mimeType, url}`` references for the log — the bytes stay out of the event log (*Blob* in
``core/CONTEXT.md``). The live model still sees the inline bytes: adapters feed them from ``run_input`` directly.

The sink lives in a ``ContextVar`` rather than on the ``TurnContext`` because agent *tool* code
(which calls :func:`emit_artifact`) has no handle on the turn context — it only imports
``rb2.serve``. Child tasks copy the context at spawn time, and they mutate the *same* sink
object, so a tool running in a Pydantic-AI-spawned task still appends to the turn's sink.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ag_ui.core import CustomEvent, RunAgentInput

from rb2.history.blobs import BLOB_SCHEME, BlobStore

from .events import artifact_event, new_id

if TYPE_CHECKING:
    from .adapter import TurnContext

logger = logging.getLogger("serve")

# The non-text multimodal part types AG-UI models on user content (``TextInputContent`` aside).
MULTIMODAL_PART_TYPES = ("image", "audio", "video", "document")

# Server-side backstop on an uploaded file's size, independent of the composer's own cap: uploads
# ride the request body as base64 and are buffered in memory, so an oversized one is rejected before
# the run starts (a non-browser client can't bypass it by ignoring the frontend limit).
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
# The per-part cap alone leaves the message unbounded — many just-under-the-cap parts still buffer,
# dehydrate, and replay as one turn — so the message as a whole is capped too.
MAX_TOTAL_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_ATTACHMENT_COUNT = 10
# A `url` source is a *reference*; a real URL fits comfortably in 2 KB. Anything longer (or any
# `data:` URI riding a url source) is inline content dodging the caps above — it would land verbatim
# in `agui_events`, defeating the bytes-never-in-the-log invariant (*Blob* in `core/CONTEXT.md`).
MAX_URL_SOURCE_CHARS = 2048


@dataclass
class Artifact:
    """A file an agent produced during a turn."""

    name: str
    data: bytes
    mime_type: str


@dataclass
class ArtifactSink:
    """Per-turn collector of produced artifacts, drained once the run completes."""

    items: list[Artifact] = field(default_factory=list)

    def add(self, artifact: Artifact) -> None:
        self.items.append(artifact)


_current_sink: contextvars.ContextVar[ArtifactSink | None] = contextvars.ContextVar(
    "ragbits_artifact_sink", default=None
)


def set_artifact_sink(sink: ArtifactSink) -> contextvars.Token:
    """Install ``sink`` as the current turn's sink; pass the token to :func:`reset_artifact_sink`."""
    return _current_sink.set(sink)


def reset_artifact_sink(token: contextvars.Token) -> None:
    _current_sink.reset(token)


def emit_artifact(name: str, data: bytes, mime_type: str) -> None:
    """Hand a file the agent produced back to the user.

    Call this from inside an agent tool during a served turn (``import rb2;
    rb2.emit_artifact(...)``). The file is buffered in the turn's sink; the serving layer
    persists the bytes and streams a ``ragbits.artifact`` event before the run finishes. Outside a
    served turn (e.g. the standalone ``agent.py`` chatbot loop) it is a no-op with a warning, so the
    same agent code runs either way.
    """
    sink = _current_sink.get()
    if sink is None:
        logger.warning("emit_artifact(%r) called outside a served turn — ignored", name)
        return
    sink.add(Artifact(name=name, data=data, mime_type=mime_type))


def _blob_id(ref: str) -> str:
    """The path-safe id for a ``blob://<sha256>`` ref — what ``GET /blobs/{id}`` takes."""
    return ref[len(BLOB_SCHEME) :] if ref.startswith(BLOB_SCHEME) else ref


def blob_ref(blob_id: str) -> str:
    """Reconstruct the ``blob://`` ref the blob store expects from a ``/blobs/{id}`` path id."""
    return blob_id if blob_id.startswith(BLOB_SCHEME) else f"{BLOB_SCHEME}{blob_id}"


async def drain_artifacts(ctx: TurnContext) -> AsyncIterator[CustomEvent]:
    """Persist each artifact produced this turn to the blob store and yield its event.

    Called by every adapter just before it emits ``RUN_FINISHED`` (Pydantic AI does it from the
    SDK's ``on_complete`` hook). No sink, or an empty one, yields nothing.
    """
    sink = _current_sink.get()
    if sink is None or not sink.items:
        return
    for art in sink.items:
        url = await _store_artifact(ctx, art)
        yield artifact_event(new_id(), art.name, art.mime_type, url)
    sink.items.clear()


async def _store_artifact(ctx: TurnContext, art: Artifact) -> str:
    """Put an artifact's bytes in the tenant's blob store; return its ``/blobs/{id}`` download url.

    The blob write is a synchronous DB call, so it runs off-thread to keep the streaming event loop
    responsive (the same pattern the app's turn persistence uses). Falls back to an inline ``data:``
    URI when no blob store is wired (unit tests without a DB) — the served app always sets
    ``ctx.blob_store``.
    """
    if ctx.blob_store is None:
        encoded = base64.b64encode(art.data).decode("ascii")
        return f"data:{art.mime_type};base64,{encoded}"
    ref = await asyncio.to_thread(ctx.blob_store.put, art.data, art.mime_type, tenant_id=ctx.tenant_id)
    # Record the ref so the turn's persistence links it to this conversation — the download
    # route authorizes through those links (conversation_blobs), never through event text.
    ctx.blob_refs.append(ref)
    return f"/blobs/{_blob_id(ref)}"


def _decode_data_source(value: str) -> bytes:
    """Decode an ``InputContentDataSource.value`` (raw base64, or a ``data:...;base64,`` URI)."""
    if value.startswith("data:") and ";base64," in value:
        value = value.split(";base64,", 1)[1]
    return base64.b64decode(value)


def attachment_parts(run_input: RunAgentInput) -> list[Any]:
    """The trailing user message's non-text multimodal parts (uploaded files), in order.

    Empty unless the run carries new input whose trailing message is a user message with list
    content (ADR 0005) — i.e. exactly the parts an upload adds.
    """
    messages = run_input.messages or []
    message = messages[-1] if messages else None
    if getattr(message, "role", None) != "user":
        return []
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return []
    return [part for part in content if getattr(part, "type", None) in MULTIMODAL_PART_TYPES]


def _estimated_bytes(value: str) -> int:
    """Decoded size of a base64 ``data`` source, estimated from its length (no full decode)."""
    if value.startswith("data:") and ";base64," in value:
        value = value.split(";base64,", 1)[1]
    return (len(value) * 3) // 4


def _is_inline_url_source(value: str) -> bool:
    """A ``url`` source that is really inline content: a ``data:`` URI, or too long to be a URL."""
    return value.lstrip().lower().startswith("data:") or len(value) > MAX_URL_SOURCE_CHARS


def reject_attachments(parts: list[Any]) -> tuple[str, str] | None:
    """Why this message's attachments must be refused, as ``(message, code)`` — ``None`` accepts.

    The server-side backstop, checked before anything is streamed, stored, or run: per-part ``data``
    sources against ``MAX_ATTACHMENT_BYTES`` (estimated from the base64 length, nothing is decoded
    just to be rejected), ``url`` sources against :func:`_is_inline_url_source` (an upload must ride
    a ``data`` source, where the size caps apply), and the message as a whole against
    ``MAX_ATTACHMENT_COUNT`` / ``MAX_TOTAL_ATTACHMENT_BYTES``.
    """
    if len(parts) > MAX_ATTACHMENT_COUNT:
        return (f"a message may carry at most {MAX_ATTACHMENT_COUNT} attachments", "too_many_attachments")
    total = 0
    for index, part in enumerate(parts):
        source = getattr(part, "source", None)
        source_type = getattr(source, "type", None)
        if source_type == "data":
            size = _estimated_bytes(source.value)
            if size > MAX_ATTACHMENT_BYTES:
                limit_mb = MAX_ATTACHMENT_BYTES // (1024 * 1024)
                return (
                    f"attachment {_attachment_name(part, index)!r} exceeds the {limit_mb} MB upload limit",
                    "attachment_too_large",
                )
            total += size
        elif source_type == "url" and _is_inline_url_source(source.value):
            return (
                f"attachment {_attachment_name(part, index)!r}: a url source must be a short URL, "
                "not inline data (upload file bytes as a data source)",
                "attachment_invalid",
            )
    if total > MAX_TOTAL_ATTACHMENT_BYTES:
        limit_mb = MAX_TOTAL_ATTACHMENT_BYTES // (1024 * 1024)
        return (f"attachments exceed the {limit_mb} MB combined upload limit", "attachments_too_large")
    return None


def dehydrate_attachments(
    parts: list[Any], blob_store: BlobStore | None, tenant_id: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """Store each attachment's bytes as a tenant blob; return the ``{name, mimeType, url, kind}``
    refs for the event log plus the ``blob://`` refs of the blobs actually stored here.

    Inline (``data``) sources are dehydrated to ``/blobs/{id}`` references so the bytes never enter
    the event log; ``url`` sources are recorded as-is — *except* blob-shaped and inline-shaped
    (``data:``/overlong — see :func:`_is_inline_url_source`) ones. A legitimate
    client never sends a ``url`` source pointing at ``/blobs/...`` or ``blob://...`` (uploads ride
    ``data`` sources, and replays never re-send attachments — ADR 0005); only a caller trying
    to smuggle a ref it doesn't own into its own transcript does, so those are dropped. The second
    return value feeds the turn's ``conversation_blobs`` links — download authorization comes from
    blobs the server stored for this conversation, never from strings in the log. Undecodable or
    blob-store-less inline parts are skipped rather than bloating the log with base64.
    """
    refs: list[dict[str, Any]] = []
    stored: list[str] = []
    for index, part in enumerate(parts):
        source = getattr(part, "source", None)
        kind = getattr(part, "type", "document")
        mime = getattr(source, "mime_type", None) or "application/octet-stream"
        name = _attachment_name(part, index)
        source_type = getattr(source, "type", None)
        if source_type == "data":
            if blob_store is None:
                continue
            try:
                data = _decode_data_source(source.value)
            except (binascii.Error, ValueError):
                logger.warning("skipping attachment %d: undecodable base64", index)
                continue
            ref = blob_store.put(data, mime, tenant_id=tenant_id)
            stored.append(ref)
            url = f"/blobs/{_blob_id(ref)}"
        elif source_type == "url":
            if source.value.startswith((BLOB_SCHEME, "/blobs/")):
                logger.warning("skipping attachment %d: url source must not point at the blob store", index)
                continue
            if _is_inline_url_source(source.value):
                # Defense in depth behind reject_attachments: inline content must never reach the log
                # through a url source, whichever path led here.
                logger.warning("skipping attachment %d: url source carries inline data or is too long", index)
                continue
            url = source.value
        else:
            continue
        refs.append({"name": name, "mimeType": mime, "url": url, "kind": kind})
    return refs, stored


def _attachment_name(part: Any, index: int) -> str:
    """A display name for an attachment — the client-supplied metadata name, else a positional one."""
    metadata = getattr(part, "metadata", None)
    if isinstance(metadata, dict):
        name = metadata.get("name") or metadata.get("filename")
        if name:
            return str(name)
    return f"attachment-{index + 1}"
