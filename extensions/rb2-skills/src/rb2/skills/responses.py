"""The typed answers of the company skill and submission routes, and the status an author sees.

The models are the routes' ``response_model``, so the shape a client reads is the one written
here. A field the server does not fill yet (``tags``, ``counts``, the author's ``display_name``) is
there already, as ``null``, so a page can be built against the final shape.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .company import CompanySkill, Tier
from .submissions import OPEN_STATES, Submission, SubmissionKind, SubmissionState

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

    @classmethod
    def of(cls, submission: Submission) -> SubmissionResponse:
        pull = submission.pull
        return cls(state=pull.state, url=pull.url, number=pull.number, kind=submission.kind, notes=submission.notes)


class CompanySkillAuthor(BaseModel):
    """Who wrote a company skill: the user id the mirror stores, unknown until a merge names it."""

    model_config = ConfigDict(extra="ignore")

    id: str | None
    display_name: str | None = None


class CompanySkillCounts(BaseModel):
    """How many people voted for and installed a skill; each is ``null`` until it is counted."""

    model_config = ConfigDict(extra="ignore")

    votes: int | None = None
    installs: int | None = None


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
    tags: list[str] | None = None
    counts: CompanySkillCounts | None = None

    @classmethod
    def of(
        cls, skill: CompanySkill, *, added: bool, mine: bool, draft: bool, submission: Submission | None
    ) -> CompanySkillResponse:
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
            author=CompanySkillAuthor(id=skill.author),
        )


class CompanySkillsResponse(BaseModel):
    """``GET /api/skills/company``: the company's skills, ``core`` first, in the skill format ``format``."""

    model_config = ConfigDict(extra="ignore")

    format: str
    skills: list[CompanySkillResponse]


__all__ = [
    "AuthorStatus",
    "CompanySkillAuthor",
    "CompanySkillCounts",
    "CompanySkillResponse",
    "CompanySkillsResponse",
    "SubmissionResponse",
    "author_status",
]
