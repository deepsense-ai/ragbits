"""An answer too long for one Slack message: a readable lead in the thread, the whole as a file.

Slack caps what one message carries, and a long answer cut mid-sentence loses its end. Over the
channel's ``long_answer_chars`` the message keeps a lead — cut at a line boundary, with a fence the
cut lands inside closed again — and a note, and the complete Markdown is uploaded into the same
thread as a ``.md`` file (``files_upload_v2``, scope ``files:write``). When the upload is refused —
the scope was never granted, Slack is down — the answer is truncated instead, with a note saying so,
rather than lost (ADR 0178).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .i18n import tr

#: The uploaded file's name starts with this, so a person can tell the bot's files apart.
FILENAME_PREFIX = "full-answer"
DOCUMENT_TITLE = "Full answer"
POINTER_NOTE = "_Too long for one Slack message — the full answer is attached as `{filename}`._"
TRUNCATED_NOTE = "_… (the answer was too long for Slack and was cut here)_"
_ELLIPSIS = "…"
_FENCE = "```"
_MIN_LEAD_CHARS = 200
#: What a lead may grow by past its budget: the ellipsis, a closing fence, the blank line before the note.
_LEAD_SLACK = len(_ELLIPSIS) + len(f"\n{_FENCE}") + 2


@dataclass(frozen=True)
class LongAnswer:
    """An over-long answer split for Slack: the lead to post and the document to upload."""

    lead: str
    document: str
    filename: str
    title: str = DOCUMENT_TITLE

    @property
    def note(self) -> str:
        return tr(POINTER_NOTE).format(filename=self.filename)


def filename_now() -> str:
    return f"{FILENAME_PREFIX}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.md"


def split(text: str, *, limit: int) -> LongAnswer | None:
    """``text`` as a lead of at most ``limit`` characters plus the whole as a document, or ``None``
    when it already fits. The lead leaves room for the pointer note."""
    body = text.strip()
    if len(body) <= limit:
        return None
    filename = filename_now()
    budget = max(_MIN_LEAD_CHARS, limit - len(tr(POINTER_NOTE).format(filename=filename)) - _LEAD_SLACK)
    return LongAnswer(lead=lead_of(body, budget), document=body, filename=filename)


def lead_of(body: str, budget: int) -> str:
    """The first ``budget`` characters of ``body``, cut at a line boundary when one is in the second
    half, ending in an ellipsis — with a code fence the cut lands inside closed, so the lead is
    valid Markdown on its own."""
    cut = body[:budget]
    boundary = cut.rfind("\n")
    if boundary >= budget // 2:
        cut = cut[:boundary]
    return closed(cut.rstrip() + _ELLIPSIS)


def cut_at_line(text: str, budget: int) -> str:
    """The longest prefix of ``text`` within ``budget`` that ends at a line boundary (a hard cut
    when no boundary falls in the second half) — how much of an over-long stream still goes out."""
    if len(text) <= budget:
        return text
    cut = text[:budget]
    boundary = cut.rfind("\n")
    return cut[:boundary] if boundary >= budget // 2 else cut


def closed(markdown: str) -> str:
    """``markdown`` with an unbalanced trailing code fence closed."""
    return markdown + f"\n{_FENCE}" if markdown.count(_FENCE) % 2 else markdown


def truncate(text: str, limit: int) -> str:
    """``text`` cut to fit ``limit`` with :data:`tr(TRUNCATED_NOTE)` — the fallback when the file
    could not be uploaded."""
    body = text.strip()
    if len(body) <= limit:
        return body
    return (
        lead_of(body, max(_MIN_LEAD_CHARS, limit - len(tr(TRUNCATED_NOTE)) - _LEAD_SLACK)) + "\n\n" + tr(TRUNCATED_NOTE)
    )


__all__ = [
    "DOCUMENT_TITLE",
    "LongAnswer",
    "POINTER_NOTE",
    "TRUNCATED_NOTE",
    "closed",
    "cut_at_line",
    "filename_now",
    "lead_of",
    "split",
    "truncate",
]
