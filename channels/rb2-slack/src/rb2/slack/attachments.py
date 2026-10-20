"""Files a person attached in Slack, carried into the turn the way an upload is (ADR 0178).

Whether the agent reads attachments at all is the application's decision, not the channel's:
``RagbitsApp.set_uploads(...)`` turns uploads on for every channel, under one set of caps the
runtime's request gate enforces (ADR 0102, ADR 0168). Where uploads are on, each file is downloaded
with the bot token — the token current at that moment, from the channel's token provider — and
handed to the turn as native AG-UI multimodal content on the user message (``ImageInputContent`` …
``DocumentInputContent`` with a base64 ``data`` source and ``metadata.name``), exactly what the web
composer sends (ADR 0011). The runtime then judges, dehydrates and records them like any upload.

A Slack message is already sent when its files are read, so a file that cannot be taken is
*skipped with a reason* — named in a note under the answer — rather than refusing the whole message
at the gate. The reasons are judged against the same caps the gate holds (``runtime.upload_limits``),
first on what Slack declares and then on the bytes: a file Slack will not hand over (``external``,
``tombstone``, ``hidden_by_limit``), one too large or of a type the application does not accept, one
that would take the message past its combined size or its count, and a download that failed — an
HTML answer is Slack's sign-in page, i.e. the token was refused.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ag_ui.core import (
    AudioInputContent,
    DocumentInputContent,
    ImageInputContent,
    InputContentDataSource,
    VideoInputContent,
)
from rb2.core.artifacts import UploadLimits

from .client import DownloadTooLarge, SlackClient
from .events import SlackFile

logger = logging.getLogger("serve")

_NOT_DOWNLOADABLE = frozenset({"external", "tombstone", "hidden_by_limit"})
_HTTP_ERROR = 400
_FALLBACK_MIME = "application/octet-stream"
_KINDS = {"image/": ImageInputContent, "audio/": AudioInputContent, "video/": VideoInputContent}


@dataclass(frozen=True)
class SkippedFile:
    """A file the turn does not carry, and why — in words for the person who attached it."""

    name: str
    reason: str


def skipped_note(skipped: Sequence[SkippedFile]) -> str:
    """The note under the answer naming each file that was not read; empty when none was skipped."""
    if not skipped:
        return ""
    items = "; ".join(f"`{file.name}` ({file.reason})" for file in skipped)
    return f"\n\n_I couldn't read: {items}._"


async def read_files(
    files: Sequence[SlackFile], client: SlackClient, limits: UploadLimits
) -> tuple[list[Any], list[SkippedFile]]:
    """Download what the caps allow; returns ``(parts, skipped)`` — never raises for a file."""
    parts: list[Any] = []
    skipped: list[SkippedFile] = []
    seen: set[str] = set()
    total = 0
    mb = 1024 * 1024
    for file in files:
        if file.id and file.id in seen:
            continue
        seen.add(file.id)
        if len(parts) >= limits.max_count:
            skipped.append(SkippedFile(file.name, f"a message carries at most {limits.max_count} files"))
            continue
        mime = file.mimetype or _FALLBACK_MIME
        if reason := _refusal(file, mime, total, limits):
            skipped.append(SkippedFile(file.name, reason))
            continue
        assert file.url_private_download is not None
        try:
            download = await client.download_file(file.url_private_download, max_bytes=limits.max_bytes)
        except DownloadTooLarge:
            skipped.append(SkippedFile(file.name, f"too large (over {limits.max_bytes / mb:g} MB)"))
            continue
        except Exception:
            logger.warning("Slack: downloading file %s failed", file.id, exc_info=True)
            skipped.append(SkippedFile(file.name, "download failed"))
            continue
        if download.status_code >= _HTTP_ERROR or download.content_type.startswith("text/html"):
            # An HTML answer is Slack's sign-in page: the bot token was refused (files:read missing).
            logger.warning(
                "Slack: file %s answered %s (%s) — is files:read granted?",
                file.id,
                download.status_code,
                download.content_type,
            )
            skipped.append(SkippedFile(file.name, "download failed"))
            continue
        if total + len(download.data) > limits.max_total_bytes:
            skipped.append(SkippedFile(file.name, f"over the {limits.max_total_bytes / mb:g} MB combined limit"))
            continue
        total += len(download.data)
        parts.append(_part(file.name, mime, download.data))
    return parts, skipped


def _refusal(file: SlackFile, mime: str, total: int, limits: UploadLimits) -> str | None:
    """Why ``file`` is skipped without downloading it, on what Slack declares."""
    mb = 1024 * 1024
    if file.mode in _NOT_DOWNLOADABLE or not file.url_private_download:
        return "Slack does not let the bot download it"
    if limits.allowed_mime_types is not None and mime not in limits.allowed_mime_types:
        return f"{mime} files are not accepted"
    if file.size is not None and file.size > limits.max_bytes:
        return f"too large (over {limits.max_bytes / mb:g} MB)"
    if file.size is not None and total + file.size > limits.max_total_bytes:
        return f"over the {limits.max_total_bytes / mb:g} MB combined limit"
    return None


def _part(name: str, mime: str, data: bytes) -> Any:
    kind = next((cls for prefix, cls in _KINDS.items() if mime.startswith(prefix)), DocumentInputContent)
    source = InputContentDataSource(value=base64.b64encode(data).decode("ascii"), mime_type=mime)
    return kind(source=source, metadata={"name": name})


__all__ = ["SkippedFile", "read_files", "skipped_note"]
