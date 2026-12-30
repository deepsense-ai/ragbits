"""The typed answers of the company skill and submission routes, and the status an author sees.

The models are the routes' ``response_model``, so the shape a client reads is the one written
here. A field the server does not fill yet (``counts.votes``, the author's ``display_name``) is
there already, as ``null``, so a page can be built against the final shape.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .bundle import InvocationMode
from .company import CompanySkill, Tier
from .submissions import OPEN_STATES, PublishRule, Submission, SubmissionKind, SubmissionState

#: What the author of a company skill sees about it (:func:`author_status`).
AuthorStatus = Literal[
    "published",
    "in_review",
    "changes_requested",
    "checks_failed",
    "not_accepted",
    "removal_in_review",
]


def author_status(*, mine: bool, state: SubmissionState | None, kind: SubmissionKind | None) -> AuthorStatus:
    """The status of a company skill for the caller, from their own submission of its name.

    Every company skill is published, so the statuses are the author's ones that apply after
    the first merge; "Personal" is a personal skill's and never shows here. Core and contrib,
    added or not, read the same: the tier and the add do not change what the author does next.

    - not the caller's skill: ``published``; a submission of the name is not about this skill;
    - an open or changes-requested ``remove``: ``removal_in_review``;
    - an open new version: ``in_review``; or, when the author has to act on it,
      ``changes_requested`` or ``checks_failed``;
    - a closed new version: ``not_accepted``; a closed ``remove`` leaves the skill as it was;
    - otherwise (no submission, or ``merged`` while the mirror catches up): ``published``.
    """
    if not mine:
        return "published"
    if state in OPEN_STATES:
        if kind == "remove":
            return "removal_in_review"
        if state == "changes_requested" or state == "checks_failed":
            return state
        return "in_review"
    if state == "closed" and kind != "remove":
        return "not_accepted"
    return "published"


class SubmissionResponse(BaseModel):
    """A pull request publishing a skill, as the author sees it."""

    model_config = ConfigDict(extra="ignore")

    state: SubmissionState
    url: str
    number: int
    kind: SubmissionKind
    notes: str
    #: When the submission was opened or last changed state; ``null`` for a row stored without one.
    updated_at: datetime | None = None

    @classmethod
    def of(cls, submission: Submission) -> SubmissionResponse:
        pull = submission.pull
        return cls(
            state=pull.state,
            url=pull.url,
            number=pull.number,
            kind=submission.kind,
            notes=submission.notes,
            updated_at=submission.updated_at,
        )


#: Why a Submit would be refused, for the panel to word it (:class:`PublishCheckResponse`).
PublishRefusal = Literal[
    "publishing_off",
    "not_found",
    "runs_code",
    "nothing_to_submit",
    "name_taken",
    "in_review",
    "merged",
    "not_publishable",
]


class PublishCheckResponse(BaseModel):
    """What a Submit of one skill would do, without doing it: the ``kind`` it would open, or why not.

    ``reason`` is the server's own sentence for the refusal; ``refusal`` names its kind, and for
    ``not_publishable`` ``rule`` names the company repos' rule the skill breaks.
    """

    model_config = ConfigDict(extra="ignore")

    kind: SubmissionKind | None
    refusal: PublishRefusal | None = None
    reason: str | None = None
    rule: PublishRule | None = None
    #: The longest ``description`` the company repos take, so a client words ``description_too_long`` with it.
    max_description_chars: int | None = None


class CompanySkillAuthor(BaseModel):
    """Who wrote a company skill. ``id`` is the caller's own user id on their own skills and ``null`` on
    anyone else's, since a user id can be an email address."""

    model_config = ConfigDict(extra="ignore")

    id: str | None
    display_name: str | None = None


class CompanySkillCounts(BaseModel):
    """How many people voted for and installed a skill; each is ``null`` until it is counted."""

    model_config = ConfigDict(extra="ignore")

    votes: int | None = None
    installs: int | None = None


class UnavailableResponse(BaseModel):
    """A part of the skill this deployment does not do; ``executes`` when it would run code."""

    model_config = ConfigDict(extra="ignore")

    kind: str
    detail: str
    executes: bool


class BundleFileResponse(BaseModel):
    """One file beside ``SKILL.md``: its path, media type and size, never its bytes."""

    model_config = ConfigDict(extra="ignore")

    path: str
    content_type: str
    size: int


class CompanySkillResponse(BaseModel):
    """One company skill with what the caller has done with it."""

    model_config = ConfigDict(extra="ignore")

    name: str
    description: str
    tier: Tier
    version: int
    added: bool
    mine: bool
    draft: bool
    submission: SubmissionResponse | None
    status: AuthorStatus
    commit: str
    synced_at: datetime | None
    author: CompanySkillAuthor
    mode: InvocationMode = "both"
    argument_hint: str | None = None
    unavailable: list[UnavailableResponse] = []
    files: list[BundleFileResponse] = []
    metadata: dict[str, Any] = {}
    #: Where a person reads the source; ``null`` when the app gave the mirror no URL.
    source_url: str | None = None
    #: ``metadata.tags``, split at commas; always a list now, still typed nullable as it was before it was filled.
    tags: list[str] | None = None
    #: ``metadata.works_in``; ``null`` when the skill does not say.
    works_in: str | None = None
    counts: CompanySkillCounts | None = None
    #: When the skill last changed in the repo; ``null`` when the app does not say (show ``synced_at``).
    updated_at: datetime | None = None

    @classmethod
    def of(
        cls,
        skill: CompanySkill,
        *,
        added: bool,
        mine: bool,
        draft: bool,
        submission: Submission | None,
        installs: int | None = None,
    ) -> CompanySkillResponse:
        record = skill.record
        return cls(
            name=skill.record.name,
            description=skill.record.description,
            tier=skill.tier,
            version=skill.version,
            added=added,
            mine=mine,
            draft=draft,
            submission=None if submission is None else SubmissionResponse.of(submission),
            status=author_status(
                mine=mine,
                state=None if submission is None else submission.pull.state,
                kind=None if submission is None else submission.kind,
            ),
            commit=skill.commit,
            synced_at=skill.synced_at,
            author=CompanySkillAuthor(id=skill.author if mine else None),
            mode=record.mode,
            argument_hint=record.manifest.argument_hint,
            unavailable=[
                UnavailableResponse(kind=u.kind, detail=u.detail, executes=u.executes) for u in record.unavailable
            ],
            files=[BundleFileResponse(path=f.path, content_type=f.content_type, size=f.size) for f in record.files],
            metadata=dict(record.manifest.metadata),
            source_url=skill.url,
            tags=list(record.manifest.tags),
            works_in=record.manifest.works_in,
            counts=None if installs is None else CompanySkillCounts(installs=installs),
            updated_at=skill.updated_at,
        )


class CompanySkillsResponse(BaseModel):
    """``GET /api/skills/company``: the company's skills, ``core`` first, in the skill format ``format``."""

    model_config = ConfigDict(extra="ignore")

    format: str
    skills: list[CompanySkillResponse]


__all__ = [
    "AuthorStatus",
    "BundleFileResponse",
    "CompanySkillAuthor",
    "CompanySkillCounts",
    "CompanySkillResponse",
    "CompanySkillsResponse",
    "PublishCheckResponse",
    "PublishRefusal",
    "SubmissionResponse",
    "UnavailableResponse",
    "author_status",
]
