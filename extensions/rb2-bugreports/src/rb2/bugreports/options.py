"""What ``bugreports(...)`` was handed: the deliveries and the wording the dialog shows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from .delivery import BugReportDelivery
from .transcript import DEFAULT_MAX_TRANSCRIPT_CHARS, DEFAULT_MAX_TURNS

if TYPE_CHECKING:
    from rb2.core.principal import Principal
    from rb2.ext import Principal

    from . import BugReportRequest


class ReportPolicy(Protocol):
    """Application admission checks, before a report is stored or delivered."""

    async def validate(self, db: Database, principal: Principal, report: BugReportRequest) -> None: ...


@dataclass
class BugReportOptions:
    """The extension's configuration, held by the extension object (ADR 0098), never by the app.

    ``deliveries`` run in order after the row is stored. ``max_transcript_turns`` bounds the
    consented excerpt a delivery sees; ``max_transcript_chars`` bounds a *selected* excerpt, which
    ``max_transcript_turns`` does not cut — a larger selection is refused with a 422 (ADR 0173).
    ``consent_label`` is what the modal prints next to the
    "include this conversation" checkbox — published, so an application can state its own terms
    ("I confirm this conversation contains no confidential information…") without forking the UI.
    ``default_include_conversation`` is the checkbox's starting state.
    """

    deliveries: list[BugReportDelivery] = field(default_factory=list)
    max_transcript_turns: int = DEFAULT_MAX_TURNS
    max_transcript_chars: int = DEFAULT_MAX_TRANSCRIPT_CHARS
    consent_label: str | None = None
    default_include_conversation: bool = True
    policy: ReportPolicy | None = None
