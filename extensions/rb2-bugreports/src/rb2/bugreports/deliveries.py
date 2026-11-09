"""Three deliveries shipped with the extension, each an ordinary :class:`BugReportDelivery` an
application configures with its own credentials and wording:

* :class:`ReviewerShare` — with the filer's consent, share the conversation with the team that
  reads reports, through the sharing extension's own pending-invite path (verified-email, tenant
  scoped: exactly what the owner could do by hand in the share dialog).
* :class:`GitHubIssue` — open an issue in a repository, from a deterministic template or from an
  application-supplied drafter (an LLM the application owns and pays for).
* :class:`SlackMessage` — post a summary to a channel, naming the issue the previous delivery
  opened.

None of them retries, and none makes filing wait on anything but itself (decision 15): a tracker
that is down loses this one delivery and nothing else. Credentials arrive as async callables so
a rotating token (a GitHub App installation token, a Slack bot token from a store) is fetched
fresh per delivery and never held in configuration.
"""

from __future__ import annotations

import asyncio
import logging
import textwrap
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

import httpx

from .delivery import (
    SHARED_CONVERSATION_ID,
    ConversationUrl,
    DeliveryResult,
    FiledReport,
    Transcript,
    shared_conversation_id,
)
from .excerpt import TITLE_PREFIX, ExcerptPolicy, ReportExcerptBuilder

logger = logging.getLogger("serve")

__all__ = ["GitHubIssue", "IssueDraft", "IssueDrafter", "ReviewerShare", "SlackMessage", "TokenProvider"]

#: Fetches the credential a delivery signs with, fresh each time.
TokenProvider = Callable[[], Awaitable[str | None]]


def _label(report: FiledReport) -> str:
    return "Bug report" if report.kind == "bug" else "Feedback"


def _shared(report: FiledReport) -> str:
    """How much of the conversation the filer shared, in the words an issue states it."""
    if not report.include_conversation:
        return "no"
    if report.message_ids:
        return f"partly ({len(report.message_ids)} selected message(s))"
    return "yes"


# --- share the conversation with the reviewers -------------------------------------------------------


class ReviewerShare:
    """Invite the reviewing team to what the filer shared, read-only, when they consented.

    Consent is ``include_conversation``; without it this delivery does nothing at all, and with it
    the invites go through ``rb2.shares`` exactly as an owner's own invite would — parked as a
    pending share per address, claimed on that address's first verified sign-in, tenant-scoped.

    **What is shared depends on the selection (ADR 0180).** With no ``message_ids`` the reviewers are
    invited to the whole conversation. With a selection an invite to the conversation would share
    more than the filer consented to, so the selected turns are copied into an *excerpt*
    conversation (:mod:`rb2.bugreports.excerpt`, ADR 0185) that the filer owns, and the reviewers
    are invited to that. ``excerpt`` says what the copy may hold (default
    :meth:`ExcerptPolicy.text_only`). It **fails closed**: if the excerpt cannot be made nothing is
    shared, the result says so, and the whole conversation is never the fallback.

    The sharing extension is an *optional* dependency, imported when the delivery runs: an app
    without it configured this delivery by mistake, and is told so in the log rather than at boot.

    Two conditions the owner-side invite also imposes are checked here, because a report filed
    under the no-auth escape hatch or by an unverified principal has no sharer to speak of: the
    filer must be a real principal with a verified address. A report failing them is still filed
    and still delivered elsewhere; only the share is skipped, with a warning (and no excerpt is made).
    The same holds when the filer's own address is the only reviewer: nobody would receive the excerpt.

    An app configures at most one ``ReviewerShare`` (a report is shared as one excerpt), and
    :func:`rb2.bugreports.bugreports` runs it before the other deliveries, so the ones that link what
    was shared (``GitHubIssue``, ``SlackMessage``) find it in ``prior`` whatever order they were listed in.
    """

    def __init__(
        self,
        emails: Sequence[str],
        *,
        excerpt: ExcerptPolicy | None = None,
        excerpt_title_prefix: str = TITLE_PREFIX,
    ) -> None:
        self.emails = tuple(dict.fromkeys(e.strip().lower() for e in emails if e and e.strip()))
        if not self.emails:
            raise ValueError("ReviewerShare needs at least one reviewer address")
        self.excerpt = excerpt or ExcerptPolicy.text_only()
        self.excerpt_title_prefix = excerpt_title_prefix
        self._db: Any = None

    async def __call__(
        self, report: FiledReport, transcript: Transcript | None, *, prior: Sequence[DeliveryResult | None]
    ) -> DeliveryResult | None:
        if not report.include_conversation or report.conversation_id is None:
            return None
        filer = report.filer
        if filer.anonymous or not filer.email_verified:
            logger.warning(
                "report %s: conversation not shared with reviewers — the filer has no verified identity to share as",
                report.report_id,
            )
            return None
        if self._db is None:
            logger.warning("report %s: ReviewerShare was never bound to a database (see bind())", report.report_id)
            return None
        try:
            from rb2.ext.record import Permission
            from rb2.shares.store import ConversationShareStore
        except ImportError:
            logger.warning("report %s: ReviewerShare is configured but rb2-shares is not installed", report.report_id)
            return None
        recipients = [email for email in self.emails if email != (filer.email or "").lower()]
        if not recipients:
            # The filer is the only reviewer: nobody would receive an excerpt, so none is made (ADR 0185).
            logger.warning("report %s: not shared — the filer is the only reviewer address", report.report_id)
            return DeliveryResult(summary="no reviewer other than the filer; nothing was shared", extra={"shared": 0})
        target = report.conversation_id
        if report.message_ids:
            try:
                target = await ReportExcerptBuilder(
                    self._db, self.excerpt, title_prefix=self.excerpt_title_prefix
                ).build(report)
            except Exception:
                logger.warning(
                    "report %s: the excerpt of the %d selected message(s) could not be made; nothing was shared",
                    report.report_id,
                    len(report.message_ids),
                    exc_info=True,
                )
                return DeliveryResult(
                    summary="the selected messages could not be shared; nothing was shared", extra={"shared": 0}
                )
        shares = ConversationShareStore(self._db)
        shared = 0
        for email in recipients:
            parked = await asyncio.to_thread(
                shares.upsert_pending_share, report.tenant_id, target, email, filer.user_id, Permission.READ
            )
            shared += int(parked)
        # Only a parked invite shares anything. An excerpt whose invites then fail stays: it is indexed
        # under the report and in the filer's Reports section, where they can delete it.
        extra: dict[str, Any] = {"shared": shared}
        if shared:
            extra[SHARED_CONVERSATION_ID] = target
        what = "excerpt" if report.message_ids else "conversation"
        return DeliveryResult(summary=f"{what} shared with {shared} reviewer(s)", extra=extra)

    def bind(self, db: Any) -> ReviewerShare:
        """Hand the delivery the app's database — the extension does this in its lifespan, so the
        application never has to; a ``ReviewerShare`` constructed in an app's ``main`` has no
        database yet."""
        self._db = db
        return self


# --- a GitHub issue -----------------------------------------------------------------------------------


class IssueDraft:
    """What goes in the issue: a title and a markdown body."""

    __slots__ = ("body", "title")

    def __init__(self, title: str, body: str) -> None:
        self.title = title
        self.body = body


class IssueDrafter(Protocol):
    """Turns a report (and the consented transcript) into an issue draft — the seam an application
    puts its model behind. Raising, or answering ``None``, falls back to the template. For a report
    that selected messages, ``GitHubIssue`` appends the link to the excerpt they were shared as, which
    a drafter has no way to know."""

    async def __call__(self, report: FiledReport, transcript: Transcript | None) -> IssueDraft | None: ...


def template_draft(
    report: FiledReport,
    transcript: Transcript | None,
    conversation_url: ConversationUrl | None,
    prior: Sequence[DeliveryResult | None] = (),
) -> IssueDraft:
    """The deterministic draft: the filer's own words, the metadata, and the link if consented. A
    report that selected messages states a partial share and links the conversation a delivery shared
    in its place (the excerpt, from ``prior``), never the source: that link opens the whole
    conversation (ADR 0180, ADR 0185)."""
    title = textwrap.shorten(f"{_label(report)}: {' '.join(report.description.split())}", width=100, placeholder="...")
    sections = [
        "## Report metadata",
        f"- Type: {report.kind}",
        f"- Reporter: {report.filer.email or report.filer.user_id}",
        f"- Conversation shared: {_shared(report)}",
        "",
        "## Description",
        report.description,
    ]
    if report.diagnostics:
        sections += ["", "## Diagnostics", *[f"- {k}: {v}" for k, v in sorted(report.diagnostics.items())]]
    shared = shared_conversation_id(prior) if report.message_ids else report.conversation_id
    if transcript is not None and shared and conversation_url is not None:
        sections += ["", "## Shared conversation", f"- {conversation_url(shared)}"]
    return IssueDraft(title=title, body="\n".join(sections))


class GitHubIssue:
    """Open an issue in ``repository`` (``owner/repo``) for every report.

    ``labels`` and ``issue_types`` map the report kind to what the repository already has — a label
    that does not exist makes the API 422, which is this delivery failing, logged, nothing more.
    GitHub silently drops ``type`` when the token lacks push access or the type is not enabled for
    the organization, so the echoed value is checked and the mismatch logged.
    """

    API_VERSION = "2022-11-28"

    def __init__(
        self,
        repository: str,
        token: TokenProvider,
        *,
        api_base_url: str = "https://api.github.com",
        labels: dict[str, str] | None = None,
        issue_types: dict[str, str] | None = None,
        draft: IssueDrafter | None = None,
        conversation_url: ConversationUrl | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.repository = repository.strip().strip("/")
        if not self.repository or "/" not in self.repository:
            raise ValueError("GitHubIssue needs a repository in owner/repo form")
        self._token = token
        self._api_base_url = api_base_url.rstrip("/")
        self.labels = labels if labels is not None else {"bug": "bug", "feedback": "enhancement"}
        self.issue_types = issue_types if issue_types is not None else {}
        self._draft = draft
        self._conversation_url = conversation_url
        self._transport = transport
        self._timeout_s = timeout_s

    async def _drafted(
        self, report: FiledReport, transcript: Transcript | None, prior: Sequence[DeliveryResult | None]
    ) -> IssueDraft:
        if self._draft is not None:
            try:
                draft = await self._draft(report, transcript)
            except Exception:
                logger.exception("report %s: issue drafter failed, falling back to the template", report.report_id)
                draft = None
            if draft is not None and draft.title.strip():
                body = draft.body
                excerpt = shared_conversation_id(prior) if report.message_ids else None
                if transcript is not None and excerpt and self._conversation_url is not None:
                    # A drafter sees the report, not what the deliveries before this one made of it, so
                    # the excerpt it was shared as is linked here, as the template links it (ADR 0185).
                    body += f"\n\n## Shared conversation\n- {self._conversation_url(excerpt)}"
                return IssueDraft(
                    title=textwrap.shorten(" ".join(draft.title.split()), width=100, placeholder="..."), body=body
                )
        return template_draft(report, transcript, self._conversation_url, prior)

    async def __call__(
        self, report: FiledReport, transcript: Transcript | None, *, prior: Sequence[DeliveryResult | None]
    ) -> DeliveryResult | None:
        token = await self._token()
        if not token:
            logger.warning("report %s: GitHub issue skipped — no token available", report.report_id)
            return None
        draft = await self._drafted(report, transcript, prior)
        payload: dict[str, Any] = {"title": draft.title, "body": draft.body}
        if label := self.labels.get(report.kind):
            payload["labels"] = [label]
        issue_type = self.issue_types.get(report.kind)
        if issue_type:
            payload["type"] = issue_type
        async with httpx.AsyncClient(
            base_url=self._api_base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": self.API_VERSION,
            },
            timeout=httpx.Timeout(self._timeout_s),
            transport=self._transport,
        ) as client:
            response = await client.post(f"/repos/{self.repository}/issues", json=payload)
            response.raise_for_status()
            body = response.json()
        applied = (body.get("type") or {}).get("name")
        if issue_type and applied != issue_type:
            logger.warning(
                "GitHub issue #%s was created with issue type %r instead of the requested %r",
                body.get("number"),
                applied,
                issue_type,
            )
        return DeliveryResult(
            external_ref=body["html_url"],
            summary=f"Issue #{body['number']}",
            extra={"number": body["number"], "title": body.get("title"), "issue_type": applied},
        )


# --- a Slack message ----------------------------------------------------------------------------------


class SlackMessage:
    """Post the report to a channel through ``chat.postMessage``; mention the reporter when their
    address resolves to a workspace member. Reads the previous deliveries' results, so a
    :class:`GitHubIssue` ahead of it in the list is linked from the message."""

    def __init__(
        self,
        channel: str,
        token: TokenProvider,
        *,
        conversation_url: ConversationUrl | None = None,
        api_base_url: str = "https://slack.com/api",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.channel = (
            channel if channel.startswith(("#", "C", "G", "D")) and not channel[0].islower() else f"#{channel}"
        )
        self._token = token
        self._conversation_url = conversation_url
        self._api_base_url = api_base_url.rstrip("/")
        self._transport = transport
        self._timeout_s = timeout_s

    async def _reporter(self, client: httpx.AsyncClient, email: str | None) -> str:
        if not email:
            return "unknown"
        try:
            response = await client.get("/users.lookupByEmail", params={"email": email})
            data = response.json()
            user_id = (data.get("user") or {}).get("id") if data.get("ok") else None
        except Exception:
            user_id = None
        return f"<@{user_id}> ({email})" if user_id else email

    def _text(self, report: FiledReport, reporter: str, prior: Sequence[DeliveryResult | None]) -> str:
        icon = ":warning:" if report.kind == "bug" else ":speech_balloon:"
        excerpt = shared_conversation_id(prior) if report.message_ids else None
        if report.include_conversation and report.conversation_id and report.message_ids:
            # The source's link opens the whole conversation; the filer shared only some of it, so the
            # link, when there is one, is the excerpt a delivery made of it (ADR 0180, ADR 0185).
            partly = f"partly shared: {len(report.message_ids)} selected message(s)"
            if excerpt and self._conversation_url is not None:
                conversation = f"<{self._conversation_url(excerpt)}|View excerpt> ({partly})"
            else:
                conversation = f"_Part of the conversation was shared ({len(report.message_ids)} selected message(s))_"
        elif report.include_conversation and report.conversation_id and self._conversation_url is not None:
            conversation = f"<{self._conversation_url(report.conversation_id)}|View conversation>"
        elif report.conversation_id:
            conversation = "_Conversation was not shared_"
        else:
            conversation = "_No conversation_"
        lines = [
            f"{icon} *{_label(report)}*",
            f"*Reporter:* {reporter}",
            f"*Description:* {report.description}",
            f"*Conversation:* {conversation}",
        ]
        for result in prior:
            if result is not None and result.external_ref:
                lines.append(f"*Tracker:* <{result.external_ref}|{result.summary or result.external_ref}>")
        return "\n".join(lines)

    async def __call__(
        self, report: FiledReport, transcript: Transcript | None, *, prior: Sequence[DeliveryResult | None]
    ) -> DeliveryResult | None:
        token = await self._token()
        if not token:
            logger.warning("report %s: Slack message skipped — no token available", report.report_id)
            return None
        async with httpx.AsyncClient(
            base_url=self._api_base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(self._timeout_s),
            transport=self._transport,
        ) as client:
            reporter = await self._reporter(client, report.filer.email)
            response = await client.post(
                "/chat.postMessage", json={"channel": self.channel, "text": self._text(report, reporter, prior)}
            )
            response.raise_for_status()
            data = response.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack refused the message: {data.get('error', 'unknown error')}")
        return DeliveryResult(summary=f"posted to {self.channel}", extra={"ts": data.get("ts")})
