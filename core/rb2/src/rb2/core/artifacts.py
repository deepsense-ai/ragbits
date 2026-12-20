"""Artifacts — files that flow in and out of an agent turn.

**Outbound** (agent → user): an agent tool calls :func:`emit_artifact` while it runs. The bytes are
collected in a per-turn :class:`ArtifactSink` (held in a ``ContextVar`` the adapter sets around the
run), then — right before ``RUN_FINISHED`` — persisted to the tenant's blob store and streamed as a
``ragbits.artifact`` CUSTOM event by :func:`drain_artifacts`. AG-UI multimodal content is input-only,
so a produced file has no native protocol shape and earns the ``ragbits.artifact`` name
(generalizing the ``ragbits.image`` precedent).

**Inbound** (user → agent): an uploaded file rides *native* AG-UI multimodal content on the trailing
user message (anything the protocol carries natively rides the protocol;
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
MULTIMODAL_PART_TYPES = ("image", "audio", "video", "document", "binary")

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


@dataclass(frozen=True)
class UploadLimits:
    """The per-message caps on attachments: what the request gate enforces and what
    ``/api/config.ui.upload_limits`` publishes for the composer to pre-validate against.

    Shared by the runtime and serving configuration. Applications normally name their caps
    through ``RagbitsApp.set_uploads(...)``; direct runtime users can construct this value.
    The browser receives only its ``to_payload()`` dictionary. Core's caps above are the
    defaults; an application narrows them so the browser refuses what the server would refuse,
    before the upload starts. ``allowed_mime_types`` ``None`` accepts any declared type; a tuple refuses a part
    whose declared type is missing or not listed — the application's content validation (an upload
    handler) still judges the bytes, this only stops the obviously wrong file at the door.
    """

    max_bytes: int = MAX_ATTACHMENT_BYTES
    max_count: int = MAX_ATTACHMENT_COUNT
    max_total_bytes: int = MAX_TOTAL_ATTACHMENT_BYTES
    allowed_mime_types: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        for name in ("max_bytes", "max_count", "max_total_bytes"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"upload limit {name} must be a positive integer, got {value!r}")
        if self.max_total_bytes < self.max_bytes:
            raise ValueError(
                f"upload limit max_total_bytes ({self.max_total_bytes}) is below max_bytes ({self.max_bytes}): "
                "a single file at the per-file cap could never be sent"
            )
        if self.allowed_mime_types is not None:
            if isinstance(self.allowed_mime_types, str):
                raise ValueError("upload limit allowed_mime_types must be a sequence of types, not one string")
            types = tuple(self.allowed_mime_types)
            for index, mime in enumerate(types):
                if not isinstance(mime, str):
                    raise TypeError(f"allowed_mime_types[{index}] must be a string")
                if not mime.strip():
                    raise ValueError(f"allowed_mime_types[{index}] must be nonempty")
            if not types:
                raise ValueError("upload limit allowed_mime_types must list at least one type, or be None for any")
            object.__setattr__(self, "allowed_mime_types", types)

    def to_payload(self) -> dict[str, Any]:
        return {
            "max_bytes": self.max_bytes,
            "max_count": self.max_count,
            "max_total_bytes": self.max_total_bytes,
            "allowed_mime_types": list(self.allowed_mime_types) if self.allowed_mime_types is not None else None,
        }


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
    content — i.e. exactly the parts an upload adds.
    """
    messages = run_input.messages or []
    message = messages[-1] if messages else None
    if getattr(message, "role", None) != "user":
        return []
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return []
    return [part for part in content if getattr(part, "type", None) in MULTIMODAL_PART_TYPES]


def replayed_attachment_parts(run_input: RunAgentInput) -> list[Any]:
    """The multimodal parts on the **newest user message** of a replay, in order — a resume's input.

    A resume run carries no new trailing user message: the client replays the whole
    conversation and the trailing entry is the assistant's interrupt summary, so
    :func:`attachment_parts` finds nothing. The file the approved rerun answers about sits on the
    newest user message instead — and that message came out of client-replayed history the request
    gate never judged, so the gate judges it here, with the same limits, before anything streams.
    Empty when that message carries plain text: an older attachment is not this turn's input.
    """
    for message in reversed(run_input.messages or []):
        if getattr(message, "role", None) != "user":
            continue
        content = getattr(message, "content", None)
        if not isinstance(content, list):
            return []
        return [part for part in content if getattr(part, "type", None) in MULTIMODAL_PART_TYPES]
    return []


def _estimated_bytes(value: str) -> int:
    """Decoded size of a base64 ``data`` source, read off its length (no full decode).

    Exact, not an upper bound, and the padding is why: ``4 * ceil(n / 3)`` characters encode *n*
    bytes, so the length alone rounds up to the next multiple of three. A file of exactly
    ``max_bytes`` — the one size the composer's check and this gate are meant to agree on, because
    ``ui.upload_limits`` publishes it — would then measure up to two bytes over: admitted
    by the browser, refused here.
    """
    if value.startswith("data:") and ";base64," in value:
        value = value.split(";base64,", 1)[1]
    return (len(value) * 3) // 4 - value[-2:].count("=")


def _decodes(value: str) -> bool:
    """Whether a ``data`` source's payload is base64 (raw, or behind a ``data:...;base64,`` prefix)."""
    if value.startswith("data:") and ";base64," in value:
        value = value.split(";base64,", 1)[1]
    try:
        base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return False
    return True


def _is_inline_url_source(value: str) -> bool:
    """A ``url`` source that is really inline content: a ``data:`` URI, or too long to be a URL."""
    return value.lstrip().lower().startswith("data:") or len(value) > MAX_URL_SOURCE_CHARS


def reject_attachments(parts: list[Any], limits: UploadLimits | None = None) -> tuple[str, str] | None:
    """Why this message's attachments must be refused, as ``(message, code)`` — ``None`` accepts.

    The server-side backstop, checked before anything is streamed, stored, or run, against
    ``limits`` (core's caps when the application set none): every part's declared type against
    ``allowed_mime_types``, per-part ``data`` sources against ``max_bytes`` (estimated from the
    base64 length, so an oversized part is refused without decoding it) and then for being base64
    at all, ``url`` sources against :func:`_is_inline_url_source` (an upload must ride a ``data``
    source, where the size caps apply), and the message as a whole against ``max_count`` /
    ``max_total_bytes``.

    Decodability is proven here, not left to dehydration: a part that cannot be decoded has no
    bytes to store, and skipping it there left the adapters forwarding its raw text to the model as
    though it were a file. The decode is one pass over an already size-capped payload, and it
    happens before any blob of a sibling part is written.
    """
    limits = limits or UploadLimits()
    if len(parts) > limits.max_count:
        return (f"a message may carry at most {limits.max_count} attachments", "too_many_attachments")
    total = 0
    for index, part in enumerate(parts):
        if getattr(part, "type", None) == "binary":
            return ("Use an image, audio, video or document source for this attachment", "attachment_invalid")
        source = getattr(part, "source", None)
        if source is None:
            return ("Missing attachment source", "attachment_invalid")
        source_type = getattr(source, "type", None)
        if source_type not in ("data", "url"):
            return ("Use inline data or a URL for this attachment", "attachment_invalid")
        mime = getattr(source, "mime_type", None)
        if limits.allowed_mime_types is not None and mime not in limits.allowed_mime_types:
            return (
                f"attachment {_attachment_name(part, index)!r} has type {mime or 'unknown'!r}, which is not accepted",
                "attachment_type_not_allowed",
            )
        if source_type == "data":
            size = _estimated_bytes(source.value)
            if size > limits.max_bytes:
                limit_mb = limits.max_bytes / (1024 * 1024)
                return (
                    f"attachment {_attachment_name(part, index)!r} exceeds the {limit_mb:g} MB upload limit",
                    "attachment_too_large",
                )
            if not _decodes(source.value):
                return (
                    f"attachment {_attachment_name(part, index)!r} is not valid base64 (upload the file again)",
                    "attachment_invalid",
                )
            total += size
        elif source_type == "url" and _is_inline_url_source(source.value):
            return (
                f"attachment {_attachment_name(part, index)!r}: a url source must be a short URL, "
                "not inline data (upload file bytes as a data source)",
                "attachment_invalid",
            )
    if total > limits.max_total_bytes:
        limit_mb = limits.max_total_bytes / (1024 * 1024)
        return (f"attachments exceed the {limit_mb:g} MB combined upload limit", "attachments_too_large")
    return None


def reject_attachment_kinds(parts: list[Any], kinds: frozenset[str] | None) -> tuple[str, str] | None:
    """Why the serving adapter cannot take these attachments, as ``(message, code)`` — ``None`` accepts.

    ``kinds`` is the adapter's declared ``attachment_kinds`` (``rb2.core.adapter.attachment_kinds_of``);
    ``None`` accepts every kind, which is what an adapter that declares nothing has always had. The
    code is ``attachment_type_not_allowed``, the one an application's ``allowed_mime_types`` already
    uses, so clients that treat it as an upload refusal need no change. Checked on a new message
    before dehydration, so a refused file never becomes a blob.
    """
    if kinds is None:
        return None
    for index, part in enumerate(parts):
        kind = getattr(part, "type", None)
        if kind in kinds:
            continue
        accepted = (
            f"this agent accepts only {', '.join(sorted(kinds))} attachments"
            if kinds
            else "this agent does not accept attachments"
        )
        return (
            f"attachment {_attachment_name(part, index)!r} is {kind or 'unknown'} content: {accepted}",
            "attachment_type_not_allowed",
        )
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
    ``data`` sources, and replays never re-send attachments); only a caller trying
    to smuggle a ref it doesn't own into its own transcript does, so those are dropped. The second
    return value feeds the turn's ``conversation_blobs`` links — download authorization comes from
    blobs the server stored for this conversation, never from strings in the log. Undecodable or
    blob-store-less inline parts are skipped rather than bloating the log with base64.
    """
    refs: list[dict[str, Any]] = []
    stored: list[str] = []
    for index, part in enumerate(parts):
        source = getattr(part, "source", None)
        if source is None:
            continue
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
