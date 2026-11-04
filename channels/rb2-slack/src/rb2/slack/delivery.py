"""The files a turn produced, delivered into its Slack thread — read as the turn's own principal.

A turn's file is announced on the wire by name and an id (``files.generated`` from rb2-files,
``ragbits.artifact`` from core); its URL is the server's authenticated download, which means nothing
to a Slack audience and is never posted. Instead the channel reads the bytes *through the runtime's
own authorization*, as the principal the turn ran as — the person in their DM, the location in a
channel — so a file reaches the thread only where that principal could have downloaded it:

- ``files.generated`` through the files extension's service, ``download(principal, file_id)``, which
  answers only for the file's owner;
- ``ragbits.artifact`` through ``AgentRuntime.read_blob(principal, blob_id)``, which answers only for
  a conversation the principal may read — and only for an id of the shape ``/blobs/<sha256>``.

What is delivered is bounded: at most :data:`MAX_FILES` a turn, :data:`MAX_FILE_BYTES` each, and only
document, image and text types Slack previews without running anything (no HTML, no SVG, no
executable). Everything else is named back to the handler with a reason, and the thread is told
the file stays with the conversation in the project — the note the reply already carries.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from .client import FileUploader, SlackClient
from .i18n import tr
from .renderer import FILE_GENERATED_EVENT, ProducedFile, ReplyTarget

logger = logging.getLogger("serve")

#: How many of one turn's files are put into the thread, and how large one may be.
MAX_FILES = 5
MAX_FILE_BYTES = 10 * 1024 * 1024
#: The types a thread gets as files: documents, images and plain data a person opens in Slack. Not
#: HTML or SVG (active content), not an archive or a binary nobody can tell the contents of.
DELIVERABLE_TYPES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "text/plain",
        "text/csv",
        "text/markdown",
        "application/json",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
#: The extension rb2-files registers under (``rb2.files.EXTENSION_ID``) — named, not imported.
FILES_EXTENSION = "files"
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")
_MAX_NAME = 120

NOT_ATTACHED = "I couldn't attach *{name}* here ({why}) — it's kept with this conversation in the project."


class Undelivered(Enum):
    """Why a file stayed out of the thread — each said to the person in words."""

    TOO_MANY = "only the first few files of a reply are attached"
    TOO_LARGE = "it is too large to attach from here"
    TYPE = "this kind of file is not attached in Slack"
    UNAVAILABLE = "it isn't available to attach"
    UPLOAD_FAILED = "Slack did not take the upload"


@dataclass(frozen=True)
class Delivery:
    """What happened to one file: ``reason`` is ``None`` when it is in the thread."""

    file: ProducedFile
    reason: Undelivered | None = None

    @property
    def delivered(self) -> bool:
        return self.reason is None

    @property
    def note(self) -> str | None:
        """The thread's sentence for a file that stayed out of it, or ``None``."""
        if self.reason is None:
            return None
        from .blocks import escape_mrkdwn

        return tr(NOT_ATTACHED).format(name=escape_mrkdwn(self.file.name), why=self.reason.value)


class _Downloads(Protocol):
    async def owned(self, principal: Any, file_id: str) -> Any | None: ...

    async def download(self, principal: Any, file_id: str) -> tuple[Any, bytes] | None: ...


async def deliver_files(
    runtime: Any,
    principal: Any,
    client: SlackClient,
    target: ReplyTarget,
    files: Sequence[ProducedFile],
    *,
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_FILE_BYTES,
) -> list[Delivery]:
    """Put ``files`` into the thread, read as ``principal``; one :class:`Delivery` per file. Never
    raises: a file that cannot go is a reason, not a failure of the reply. A client that cannot
    upload bytes (:class:`~rb2.slack.client.FileUploader`) delivers nothing."""
    outcomes: list[Delivery] = []
    uploader = client if isinstance(client, FileUploader) else None
    for file in files:
        readable = file.file_id if file.source == FILE_GENERATED_EVENT else file.blob_id
        if not readable:
            continue  # an image by an outside URL, a file with no id: nothing the runtime can authorise
        if uploader is None:
            outcomes.append(Delivery(file, Undelivered.UPLOAD_FAILED))
            continue
        if sum(1 for outcome in outcomes if outcome.reason is not Undelivered.TOO_MANY) >= max_files:
            outcomes.append(Delivery(file, Undelivered.TOO_MANY))
            continue
        outcomes.append(await _deliver_one(runtime, principal, uploader, target, file, max_bytes=max_bytes))
    return outcomes


async def _deliver_one(
    runtime: Any, principal: Any, uploader: FileUploader, target: ReplyTarget, file: ProducedFile, *, max_bytes: int
) -> Delivery:
    try:
        found = await _read(runtime, principal, file, max_bytes=max_bytes)
    except Exception:
        logger.warning("Slack: reading produced file %s failed", file.file_id, exc_info=True)
        return Delivery(file, Undelivered.UNAVAILABLE)
    if isinstance(found, Undelivered):
        return Delivery(file, found)
    data, mime_type = found
    if _base_type(mime_type) not in DELIVERABLE_TYPES:
        return Delivery(file, Undelivered.TYPE)
    if len(data) > max_bytes:
        return Delivery(file, Undelivered.TOO_LARGE)
    try:
        await uploader.upload_data(
            channel=target.channel_id,
            thread_ts=target.thread_ts,
            data=data,
            filename=safe_filename(file.name),
            title=file.name[:_MAX_NAME],
        )
    except Exception:
        logger.warning("Slack: uploading produced file %s to %s failed", file.file_id, target.channel_id, exc_info=True)
        return Delivery(file, Undelivered.UPLOAD_FAILED)
    return Delivery(file)


async def _read(runtime: Any, principal: Any, file: ProducedFile, *, max_bytes: int) -> tuple[bytes, str] | Undelivered:
    """The file's bytes and type, as ``principal`` may read them — or why not."""
    if file.source == FILE_GENERATED_EVENT:
        assert file.file_id is not None
        service = _files_service(runtime)
        if service is None:
            return Undelivered.UNAVAILABLE
        row = await service.owned(principal, file.file_id)
        if row is None:
            return Undelivered.UNAVAILABLE
        # The declared size and type are checked before a byte is read: a large file is never loaded.
        if _base_type(str(getattr(row, "mime_type", "") or "")) not in DELIVERABLE_TYPES:
            return Undelivered.TYPE
        if int(getattr(row, "size", 0) or 0) > max_bytes:
            return Undelivered.TOO_LARGE
        found = await service.download(principal, file.file_id)
        if found is None:
            return Undelivered.UNAVAILABLE
        row, data = found
        return data, str(getattr(row, "mime_type", "") or "")
    assert file.blob_id is not None
    found_blob = await runtime.read_blob(principal, file.blob_id)
    if found_blob is None:
        return Undelivered.UNAVAILABLE
    data, media_type = found_blob
    return data, str(media_type or file.mime_type or "")


def _files_service(runtime: Any) -> _Downloads | None:
    """The files extension's live service (soft dependency — a server without rb2-files has no
    generated files to deliver)."""
    extension = getattr(runtime, "extensions", {}).get(FILES_EXTENSION)
    service = getattr(getattr(extension, "hooks", None), "service", None)
    return service if hasattr(service, "download") and hasattr(service, "owned") else None


def _base_type(mime_type: str) -> str:
    return mime_type.split(";", 1)[0].strip().lower()


def safe_filename(name: str) -> str:
    """A name Slack shows and a person's machine saves as it is: no path, no control characters."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _UNSAFE_NAME.sub("_", base).strip(" ._") or "file"
    return cleaned[:_MAX_NAME]


__all__ = [
    "DELIVERABLE_TYPES",
    "Delivery",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "Undelivered",
    "deliver_files",
    "safe_filename",
]
