"""User-filed bug reports for the ragbits serving layer — a serve extension.

A complaint the user deliberately filed. Low volume, append-only, carries a triage lifecycle, and
may exist with no conversation at all ("the widget never loads") — a deliberately different record
from a message rating (see ``rb2-feedback``).

Everything a client sends crosses a trust boundary here, so this module owns the whole boundary:

- ``extra="forbid"`` on the request body — a client cannot smuggle a ``tenant_id``/``user_id``
  past the endpoint (identity comes from the ``Principal``, never the payload).
- ``Diagnostics`` is an ALLOWLIST (``extra="ignore"``): unknown client keys are dropped rather
  than persisted, every field is length-capped, and ``url`` is stripped to scheme+host+path —
  query strings routinely carry session tokens, and a bug report is read by a human later.
- ``kind`` is a ``Literal`` here rather than a storage-level constraint, so widening the set
  stays a code change.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, get_args
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Server, ServerContext, WebSurface
from rb2.ext.config import load_env

from .deliveries import GitHubIssue, IssueDraft, IssueDrafter, ReviewerShare, SlackMessage, TokenProvider
from .delivery import (
    BugReportDelivery,
    DeliveryResult,
    FiledReport,
    Transcript,
    TranscriptTurn,
    shared_conversation_id,
)
from .excerpt import EXCERPT_SDK, ExcerptError, ExcerptEvents, ExcerptPolicy, ExcerptRule, ReportExcerptBuilder
from .options import BugReportOptions, ReportPolicy
from .section import DELETE_HINT, ReportsSectionHooks
from .store import (
    EXTENSION_ID,
    SCHEMA,
    BugReportStore,
    BugReportThrottled,
    erase_conversation,
    erase_tenant,
    excerpt_dependents,
)
from .transcript import DEFAULT_MAX_TRANSCRIPT_CHARS, DEFAULT_MAX_TURNS, TurnSelection

logger = logging.getLogger(__name__)

#: A header report is one of two kinds: a bug, or a feature idea. Content complaints about a
#: specific reply belong on the message thumbs-down, not here. Widen the set here, not in storage.
BugKind = Literal["bug", "feedback"]

DESCRIPTION_MAX_CHARS = 10_000
_ID_MAX_CHARS = 200
#: How many messages one report may select. The cap bounds what a selection can share, because an
#: explicit selection is not truncated to ``max_transcript_turns`` (ADR 0180).
MESSAGE_IDS_MAX = 100

#: Bug reports are append-only and user-triggered, so an authenticated client can spam the table.
#: The guard is a count over the last hour (database-backed, so it survives restarts — a bare
#: in-memory counter would not) rather than a rate-limiter dependency this project does not have.
DEFAULT_BUG_REPORTS_PER_HOUR = 20


def bug_reports_per_hour() -> int:
    """How many reports one user may file per hour before the endpoint 429s (0 disables the guard)."""
    load_env()
    raw = os.getenv("RAGBITS_BUG_REPORTS_PER_HOUR")
    if raw is None:
        return DEFAULT_BUG_REPORTS_PER_HOUR
    try:
        return max(0, int(raw))
    except ValueError:
        # Loud fallback: an operator setting e.g. "off" to disable the guard would otherwise get
        # the default limit silently and find out from users hitting 429s. (0 disables it.)
        logger.warning(
            "ignoring malformed RAGBITS_BUG_REPORTS_PER_HOUR=%r; using the default %d",
            raw,
            DEFAULT_BUG_REPORTS_PER_HOUR,
        )
        return DEFAULT_BUG_REPORTS_PER_HOUR


class Diagnostics(BaseModel):
    """Client context that makes a report actionable. Allowlist: unknown keys are dropped."""

    model_config = ConfigDict(extra="ignore")

    run_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    user_agent: str | None = Field(default=None, max_length=500)
    url: str | None = Field(default=None, max_length=2_000)
    viewport: str | None = Field(default=None, max_length=50)

    @field_validator("url")
    @classmethod
    def _strip_url_secrets(cls, value: str | None) -> str | None:
        """Keep scheme+host+path; drop query, fragment, and any ``user:password@`` userinfo (all
        three carry credentials, and a bug report is read by a human later)."""
        if not value:
            return None
        parts = urlsplit(value)
        host = parts.netloc.rpartition("@")[-1]
        return urlunsplit((parts.scheme, host, parts.path, "", "")) or None


class BugReportRequest(BaseModel):
    """A bug or feature idea the user filed from the header. ``conversation_id`` is optional: the
    app itself might be what's broken, with no conversation in play. ``kind`` forks bug vs.
    feedback."""

    model_config = ConfigDict(extra="forbid")

    kind: BugKind = "bug"
    description: str = Field(min_length=1, max_length=DESCRIPTION_MAX_CHARS)
    conversation_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    #: The message the report is about, when it is about one. Stored as given and not checked
    #: against the log — a rating takes the same stance (ADR 0016): a thumb can reach the server
    #: before its turn commits, and the blast radius of an unknown id is one string on the
    #: filer's own report. Meaningless without a conversation, and coerced away like consent.
    message_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    include_conversation: bool = False
    #: The messages whose turns the report shares, instead of the whole conversation (ADR 0180):
    #: user or assistant message ids, resolved server-side to turns. Empty means no selection.
    #: Unknown ids are not rejected here — they select nothing; the route refuses a selection no saved
    #: turn holds (ADR 0185). Meaningless without a conversation and consent, and coerced away like them.
    message_ids: list[Annotated[str, Field(min_length=1, max_length=_ID_MAX_CHARS)]] = Field(
        default_factory=list, max_length=MESSAGE_IDS_MAX
    )
    diagnostics: Diagnostics | None = None

    @field_validator("description")
    @classmethod
    def _require_real_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("description must not be blank")
        return stripped

    @field_validator("message_ids")
    @classmethod
    def _distinct_in_order(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _no_conversation_no_consent(self) -> BugReportRequest:
        """Without a conversation there is nothing to share, and without consent a selection has
        nothing to select from. Silently coercing (rather than 422-ing) keeps a stale checkbox in
        the modal from failing an otherwise good report — the field is meaningless here, not
        contradictory."""
        if self.conversation_id is None:
            return self.model_copy(update={"include_conversation": False, "message_id": None, "message_ids": []})
        if self.message_ids and not self.include_conversation:
            return self.model_copy(update={"message_ids": []})
        return self


def bugreports(
    *,
    deliveries: Sequence[BugReportDelivery] = (),
    max_transcript_turns: int = DEFAULT_MAX_TURNS,
    max_transcript_chars: int = DEFAULT_MAX_TRANSCRIPT_CHARS,
    consent_label: str | None = None,
    default_include_conversation: bool = True,
    policy: ReportPolicy | None = None,
    excerpt_delete_hint: str = DELETE_HINT,
    reports_searchable: bool = False,
    message_action: bool = True,
) -> Extension:
    """The bug-reports extension, configured — what a host hands to ``app.use()`` (ADR 0098)::

        from rb2.bugreports import bugreports, deliveries as d
        app.use(bugreports(deliveries=[
            d.ReviewerShare(["qa@acme.com"]),
            d.GitHubIssue("acme/app", token=github_token, conversation_url=my_url),
            d.SlackMessage("#feedback", token=slack_token, conversation_url=my_url),
        ]))

    ``deliveries`` are the outlets a stored report is handed to, in this order, each best-effort
    and none retried (:mod:`rb2.bugreports.delivery`) — except a ``ReviewerShare``, which runs first
    so the deliveries after it can link what it shared; at most one may be configured, since a report
    is shared as one excerpt (ADR 0185). The store is not one of them and cannot
    be removed: the row is the record, the deliveries are copies. ``max_transcript_turns`` bounds
    what a delivery sees of a consented conversation; ``max_transcript_chars`` bounds the text of a
    *selected* excerpt, which that cut does not reach — a larger selection is refused with a 422
    (ADR 0180). ``consent_label`` and
    ``default_include_conversation`` shape the modal's consent line and are published under
    ``features.bugreports`` — the application's wording, never a fork of the dialog.
    ``policy.validate(db, principal, report)`` can reject a submission before any row,
    transcript read or delivery, for an application's additional admission rules.
    A policy may expose ``max_description_chars`` to publish its smaller limit to the UI;
    the policy's validator enforces that limit.

    ``excerpt_delete_hint`` words the confirmation for deleting an excerpt from the filer's Reports
    section. ``reports_searchable`` lets conversation search reach that section's excerpts, by title
    and by content (ADR 0183); it is off by default, since an excerpt copies turns its source still
    holds and a search would match both.

    ``message_action=False`` drops *Report this answer* under each answer; the header's Report and
    its turn selection stay (ADR 0248).
    """
    for delivery in deliveries:
        if not callable(delivery):
            raise TypeError(f"a delivery must be an async callable (see rb2.bugreports.delivery), got {delivery!r}")
    shares = [delivery for delivery in deliveries if isinstance(delivery, ReviewerShare)]
    if len(shares) > 1:
        # A report holds one excerpt and the preview answers for one policy (ADR 0185).
        raise ValueError("configure one ReviewerShare and list every reviewer address in it")
    if not isinstance(max_transcript_turns, int) or isinstance(max_transcript_turns, bool) or max_transcript_turns < 1:
        raise ValueError("max_transcript_turns must be a positive integer")
    if not isinstance(max_transcript_chars, int) or isinstance(max_transcript_chars, bool) or max_transcript_chars < 1:
        raise ValueError("max_transcript_chars must be a positive integer")
    max_chars = getattr(policy, "max_description_chars", DESCRIPTION_MAX_CHARS)
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= DESCRIPTION_MAX_CHARS:
        raise ValueError("policy max_description_chars must fit the request schema's limit")
    options = BugReportOptions(
        # The share first: it reads no `prior`, and the deliveries after it link the excerpt it made.
        deliveries=[*shares, *(delivery for delivery in deliveries if not isinstance(delivery, ReviewerShare))],
        max_transcript_turns=max_transcript_turns,
        max_transcript_chars=max_transcript_chars,
        consent_label=consent_label,
        default_include_conversation=bool(default_include_conversation),
        policy=policy,
    )
    from .router import bugreports_router

    def _config() -> dict:
        payload: dict[str, Any] = {
            "enabled": True,
            "kinds": list(get_args(BugKind)),
            "max_chars": max_chars,
            "default_include_conversation": options.default_include_conversation,
            # The route takes `message_ids`; an older server answers 422 to the unknown field, so a
            # client offers a selection only where this is true (ADR 0180). Every shipped delivery can
            # deliver one — `ReviewerShare` as an excerpt (ADR 0185) — so it is true whatever is configured.
            "selection": True,
            "message_action": bool(message_action),
        }
        if any(isinstance(delivery, ReviewerShare) for delivery in options.deliveries):
            # `POST /api/bug-reports/excerpt-preview` exists only where an excerpt is shared (ADR 0185).
            payload["excerpt_preview"] = True
        if options.consent_label is not None:
            payload["consent_label"] = options.consent_label
        return payload

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext):
        # A delivery that needs the database says so with a ``bind(db)`` (``ReviewerShare``): the
        # app configured it in `main`, before any database existed, so the binding is ours to do.
        for delivery in options.deliveries:
            bind = getattr(delivery, "bind", None)
            if callable(bind):
                bind(ctx.db)
        yield

    return Extension(
        EXTENSION_ID,
        data=Data(
            schema=SCHEMA,
            erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant, dependents=excerpt_dependents),
            reserved_sdks=(EXCERPT_SDK,),
        ),
        server=Server(
            routers=[bugreports_router(options)],
            config=_config,
            lifespan=_lifespan,
            conversation_reads=ReportsSectionHooks(
                delete_hint=excerpt_delete_hint, searchable=bool(reports_searchable)
            ),
        ),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


def extension() -> Extension:
    """The ``rb2.extensions`` entry point: bug reports with no delivery — the store alone, which
    is what a deployment that never configured a tracker should get."""
    return bugreports()


__all__ = [
    "ReportPolicy",
    "BugKind",
    "BugReportDelivery",
    "BugReportRequest",
    "BugReportStore",
    "BugReportThrottled",
    "DeliveryResult",
    "Diagnostics",
    "EXCERPT_SDK",
    "ExcerptError",
    "ExcerptEvents",
    "ExcerptPolicy",
    "ExcerptRule",
    "FiledReport",
    "GitHubIssue",
    "IssueDraft",
    "IssueDrafter",
    "ReportExcerptBuilder",
    "ReviewerShare",
    "SlackMessage",
    "TokenProvider",
    "Transcript",
    "TranscriptTurn",
    "TurnSelection",
    "bug_reports_per_hour",
    "bugreports",
    "extension",
    "shared_conversation_id",
]
