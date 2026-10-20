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

from .delivery import SHARED_CONVERSATION_ID, ConversationUrl, DeliveryResult, FiledReport, Transcript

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


def can_share_selection(deliveries: Sequence[Any]) -> bool:
    """Whether a report that selects messages can be delivered anywhere.

    A server whose every delivery is a :class:`ReviewerShare` shares the conversation whole, so a
    selection reaches nobody; with no deliveries at all the row is the whole outcome and a selection
    is stored as the filer's record of it. The route refuses a selection where this is false, and
    ``features.bugreports.selection`` publishes the same answer, so a client never offers a picker
    the route would answer 422 to.
    """
    return not deliveries or not all(isinstance(d, ReviewerShare) for d in deliveries)


# --- share the conversation with the reviewers -------------------------------------------------------


class ReviewerShare:
    """Invite the reviewing team to the conversation, read-only, when the filer consented.

    Consent is ``include_conversation``; without it this delivery does nothing at all, and with it
    the invites go through ``rb2.shares`` exactly as an owner's own invite would — parked as a
    pending share per address, claimed on that address's first verified sign-in, tenant-scoped.
    A share is of the *whole* conversation, so a report that selected messages (``message_ids``,
    ADR 0173) is not shared at all: consent to some turns is not consent to the rest, and this
    delivery has no way to share part of one. It is skipped with a warning.

    The sharing extension is an *optional* dependency, imported when the delivery runs: an app
    without it configured this delivery by mistake, and is told so in the log rather than at boot.

    Two conditions the owner-side invite also imposes are checked here, because a report filed
    under the no-auth escape hatch or by an unverified principal has no sharer to speak of: the
    filer must be a real principal with a verified address. A report failing them is still filed
    and still delivered elsewhere; only the share is skipped, with a warning.
    """

    def __init__(self, emails: Sequence[str]) -> None:
        self.emails = tuple(dict.fromkeys(e.strip().lower() for e in emails if e and e.strip()))
        if not self.emails:
            raise ValueError("ReviewerShare needs at least one reviewer address")
        self._db: Any = None

    async def __call__(
        self, report: FiledReport, transcript: Transcript | None, *, prior: Sequence[DeliveryResult | None]
    ) -> DeliveryResult | None:
        if not report.include_conversation or report.conversation_id is None:
            return None
        if report.message_ids:
            logger.warning(
                "report %s: conversation not shared with reviewers — the filer selected %d message(s) and an "
                "invite shares the whole conversation, which they did not consent to",
                report.report_id,
                len(report.message_ids),
            )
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
            from rb2.core.store import Permission
            from rb2.shares.store import ConversationShareStore
        except ImportError:
            logger.warning("report %s: ReviewerShare is configured but rb2-shares is not installed", report.report_id)
            return None
        shares = ConversationShareStore(self._db)
        shared = 0
        for email in self.emails:
            if email == (filer.email or "").lower():
                continue
            parked = await asyncio.to_thread(
                shares.upsert_pending_share,
                report.tenant_id,
                report.conversation_id,
                email,
                filer.user_id,
                Permission.READ,
            )
            shared += int(parked)
        # Only a parked invite shares anything; the whole conversation is what it shares (ADR 0173).
        extra: dict[str, Any] = {"shared": shared}
        if shared:
            extra[SHARED_CONVERSATION_ID] = report.conversation_id
        return DeliveryResult(summary=f"conversation shared with {shared} reviewer(s)", extra=extra)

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
    puts its model behind. Raising, or answering ``None``, falls back to the template."""

    async def __call__(self, report: FiledReport, transcript: Transcript | None) -> IssueDraft | None: ...


def template_draft(
    report: FiledReport, transcript: Transcript | None, conversation_url: ConversationUrl | None
) -> IssueDraft:
    """The deterministic draft: the filer's own words, the metadata, and the link if consented. A
    report that selected messages states a partial share and links nothing to the source: the link
    opens the whole conversation (ADR 0173)."""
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
    if transcript is not None and report.conversation_id and conversation_url is not None and not report.message_ids:
        sections += ["", "## Shared conversation", f"- {conversation_url(report.conversation_id)}"]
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

    async def _drafted(self, report: FiledReport, transcript: Transcript | None) -> IssueDraft:
        if self._draft is not None:
            try:
                draft = await self._draft(report, transcript)
            except Exception:
                logger.exception("report %s: issue drafter failed, falling back to the template", report.report_id)
                draft = None
            if draft is not None and draft.title.strip():
                return IssueDraft(
                    title=textwrap.shorten(" ".join(draft.title.split()), width=100, placeholder="..."), body=draft.body
                )
        return template_draft(report, transcript, self._conversation_url)

    async def __call__(
        self, report: FiledReport, transcript: Transcript | None, *, prior: Sequence[DeliveryResult | None]
    ) -> DeliveryResult | None:
        token = await self._token()
        if not token:
            logger.warning("report %s: GitHub issue skipped — no token available", report.report_id)
            return None
        draft = await self._drafted(report, transcript)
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
        if report.include_conversation and report.conversation_id and report.message_ids:
            # The link opens the whole conversation; the filer shared only some of it (ADR 0173).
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
