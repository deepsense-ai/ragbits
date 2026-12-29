"""Publishing a personal skill as a pull request to the company's ``contrib`` repo, and its status.

GitHub is the source of truth, so publishing only *proposes*: a :class:`SkillPublisher` (the app's,
over GitHub) opens a pull request and a :data:`~.store.SUBMISSIONS` row remembers it for the author.
Publishing a skill for the first time and publishing a new version of one's own company skill are
one action, :meth:`Submissions.publish`; :meth:`.copies.Copies.edit` gives the author a personal
working copy of their company skill to change first.

A name is in review for one person at a time: publishing is refused while anyone else has a pull
request of that name open, and a first publish of a name the mirror holds is refused too. The
author may always publish again into their own open pull request (in review, changes requested or
checks failed), which is how they answer the review or fix the checks.

The dev team merges, closes or reopens the pull request on GitHub; its checks (the repo's CI
validating the skill) can fail, which the author fixes by publishing again. A poller syncs the repos, then
calls :meth:`Submissions.refresh`, which reads the state of every pull request not yet settled
(open, or closed and so still reopenable): a merged one names its author on the mirrored skill,
adds it for them and removes their personal copy if it is still the submitted revision; a closed
one stays, as "Not accepted", until the author publishes again or deletes the skill. A first
publish merged while the mirror gave the name to someone else settles without touching the
publisher's copy.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, Protocol

from rb2.db import Context, ReadView, WriteView
from rb2.ext.record import now_utc

from .bundle import SkillError
from .company import CompanySkills, NameTaken, NoSuchSkill
from .service import SkillService
from .store import (
    BLOCKING_STATES,
    OPEN_STATES,
    PERSONAL_SKILLS,
    SOURCE_LINK,
    SUBMISSIONS,
    SkillAlreadyExists,
    SkillChanged,
    SkillRecord,
    retire_row,
)

logger = logging.getLogger("serve")

SubmissionState = Literal["open", "changes_requested", "checks_failed", "merged", "closed"]
#: ``remove`` is reserved for a pull request that deletes a company skill; nothing opens one yet.
SubmissionKind = Literal["publish", "version", "remove"]

#: States :meth:`Submissions.refresh` reads again: open ones, and closed ones, which can be reopened.
#: A ``merged`` row is one the mirror has not caught up with yet; it settles without reading GitHub.
FOLLOWED_STATES: frozenset[str] = OPEN_STATES | {"closed", "merged"}


#: The longest ``description`` the company repos accept.
MAX_PUBLISHED_DESCRIPTION_CHARS = 1024
#: Words the company repos refuse in a skill's name.
RESERVED_NAME_WORDS = ("claude", "anthropic")


#: Which of the company repos' rules a skill breaks (:class:`NotPublishable`).
PublishRule = Literal["description_too_long", "underscore", "double_hyphen", "reserved_word"]


class NotPublishable(SkillError):
    """The company repos would refuse the skill (422); ``rule`` names the rule it breaks."""

    def __init__(self, message: str, rule: PublishRule) -> None:
        super().__init__(message)
        self.rule: PublishRule = rule


def refuse_unpublishable(name: str, description: str) -> None:
    """Refuse what the company repos' validator refuses, before a pull request opens.

    A personal skill may keep such a name or description; only publishing it is refused.
    """
    if len(description) > MAX_PUBLISHED_DESCRIPTION_CHARS:
        raise NotPublishable(
            f"{name!r} cannot be published: its description is {len(description)} characters, "
            f"and the company repos take at most {MAX_PUBLISHED_DESCRIPTION_CHARS}",
            "description_too_long",
        )
    if "_" in name:
        raise NotPublishable(
            f"{name!r} cannot be published: the company repos take no `_` in a name; use `-`", "underscore"
        )
    if "--" in name:
        raise NotPublishable(f"{name!r} cannot be published: the company repos take no `--` in a name", "double_hyphen")
    reserved = next((word for word in RESERVED_NAME_WORDS if word in name), None)
    if reserved is not None:
        raise NotPublishable(
            f"{name!r} cannot be published: the company repos take no {reserved!r} in a name", "reserved_word"
        )


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    state: SubmissionState


class PublishFailed(SkillError):
    """The publisher could not open the pull request (502); names the failure's type, never its message."""


class RunsCode(SkillError):
    """The skill has parts that would run code, which the company repos do not take yet."""


class NothingToSubmit(SkillError):
    """The author's copy is the same as their company skill's current version."""


class MergedNotMirrored(SkillAlreadyExists):
    """The author's submission of the skill is merged, and the marketplace does not show it yet (409)."""


class SkillPublisher(Protocol):
    """Opens and reads the pull requests that publish skills; the app implements it over GitHub."""

    async def propose(
        self,
        name: str,
        files: Mapping[str, bytes],
        *,
        author: str,
        kind: SubmissionKind,
        notes: str,
        author_email: str | None = None,
    ) -> PullRequest:
        """Open (or update) the pull request for ``name``.

        ``author`` is the stable user id, to record in the change; ``author_email`` the person's
        address, when known, for the reviewers to read. Raise :class:`~.company.NameTaken` when the
        repo already holds the name, or someone else's pull request proposes it.
        """
        ...

    async def status(self, number: int) -> PullRequest: ...


@dataclass(frozen=True)
class Submission:
    name: str
    kind: SubmissionKind
    revision: str
    notes: str
    pull: PullRequest
    #: For a ``version``: the mirror's version it was proposed against; its merge settles past it.
    base_version: int | None = None
    #: When the row was last written: the publish, or the last state change :meth:`Submissions.refresh` saw.
    updated_at: datetime | None = None


class Submissions:
    """Publish, new versions and their status, over one service's store and its company mirror."""

    def __init__(self, service: SkillService, company: CompanySkills, publisher: SkillPublisher) -> None:
        self.service = service
        self.company = company
        self.publisher = publisher
        self.db = service.store.db

    async def check(self, tenant_id: str, user_id: str, name: str) -> SubmissionKind:
        """What :meth:`publish` would open for the caller's skill ``name``, or the error it would refuse with."""
        return (await self._prepare(tenant_id, user_id, name))[2]

    async def publish(
        self, tenant_id: str, user_id: str, name: str, *, notes: str = "", author_email: str | None = None
    ) -> Submission:
        """Open a pull request publishing the caller's personal skill ``name`` (module docstring).

        The pull request is opened before anything is written, so a failure there records nothing.
        ``author_email`` is shown to the reviewers; the pull request records ``user_id``.
        """
        record, files, kind, base_version = await self._prepare(tenant_id, user_id, name)
        try:
            pull = await self.publisher.propose(
                name, files, author=user_id, kind=kind, notes=notes, author_email=author_email
            )
        except SkillError:
            raise
        except Exception as exc:
            logger.exception("[skills] could not open the pull request for %r", name)
            raise PublishFailed(f"could not open the pull request: {type(exc).__name__}") from exc
        submission = Submission(name, kind, record.revision, notes, pull, base_version, now_utc())

        def write(txn: WriteView) -> None:
            # A save, rename or delete may have landed while the pull request opened.
            current = txn.get(PERSONAL_SKILLS, (tenant_id, user_id, name))
            if current is None or str(current["revision"]) != record.revision:
                raise SkillChanged(
                    f"{name!r} changed while its pull request was opening, so it is not in review; publish it again"
                )
            self._refuse_blocked(txn, tenant_id, user_id, name)
            txn.put(SUBMISSIONS, (tenant_id, user_id, name), self._row(submission))

        try:
            await self.db.awrite(write, SUBMISSIONS.module_id, replicate=Context(tenant_id))
        except SkillChanged:
            logger.warning(
                "[skills] pull request #%s (%s) for %r has no submission: the skill changed while it opened",
                pull.number,
                pull.url,
                name,
            )
            raise
        return submission

    async def _prepare(
        self, tenant_id: str, user_id: str, name: str
    ) -> tuple[SkillRecord, dict[str, bytes], SubmissionKind, int | None]:
        """The record, files, kind and base version :meth:`publish` proposes, after every refusal it makes."""
        record = await self.service.get(tenant_id, user_id, name)
        if record is None:
            raise NoSuchSkill(f"you have no skill called {name!r}")
        executes = [item.detail for item in record.unavailable if item.executes]
        if executes:
            raise RunsCode(f"{name!r} cannot be published because it would run code: " + "; ".join(executes))
        refuse_unpublishable(name, record.manifest.description or record.description)
        files = await self.service.store.aexport(record)
        kind: SubmissionKind = "publish"
        base_version: int | None = None
        company = await self.company.get(tenant_id, name)
        if company is not None:
            if company.author != user_id:
                raise NameTaken(f"a company skill is already called {name!r}")
            if await self.company.export(tenant_id, name) == files:
                raise NothingToSubmit(f"nothing changed in {name!r} since the company version")
            kind = "version"
            base_version = company.version
        await self.db.aread(lambda view: self._refuse_blocked(view, tenant_id, user_id, name))
        return record, files, kind, base_version

    @staticmethod
    def _refuse_blocked(view: ReadView, tenant_id: str, user_id: str, name: str) -> None:
        """Refuse a publish of ``name`` while someone else's pull request of it is in review, or the caller's is merged.

        The caller's own open pull request does not block: publishing again updates it.
        """
        for key, row in view.prefix(SUBMISSIONS, tenant_id):
            if key[2] != name or row["state"] not in BLOCKING_STATES:
                continue
            if key[1] == user_id:
                if row["state"] == "merged":
                    raise MergedNotMirrored(f"{name!r} is merged and reaches the marketplace soon")
                continue
            raise NameTaken(f"someone else's skill called {name!r} is already in review")

    async def for_user(self, tenant_id: str, user_id: str) -> dict[str, Submission]:
        """The person's submissions by skill name, in every state."""
        return await self.db.aread(
            lambda view: {
                key[2]: self._submission(key[2], row) for key, row in view.prefix(SUBMISSIONS, tenant_id, user_id)
            }
        )

    async def refresh(self, tenant_id: str) -> list[Submission]:
        """Read the state of every pull request not settled yet and act on the changed ones; those, in their new state.

        A pull request whose status cannot be read is logged and tried again next time. A merged one
        whose skill the mirror does not hold yet is kept as ``merged`` and settled by a later call
        (:meth:`_merged`); this relies on the caller syncing the mirror before each call. A
        submission published again, or dropped, while GitHub was read is left as it is now.
        """
        pending = await self.db.aread(
            lambda view: [
                (key[1], key[2], self._submission(key[2], row))
                for key, row in view.prefix(SUBMISSIONS, tenant_id)
                if row["state"] in FOLLOWED_STATES
            ]
        )
        changed: list[Submission] = []
        for user_id, name, submission in pending:
            if submission.pull.state == "merged":
                if await self._merged(tenant_id, user_id, submission, seen_merged=True):
                    changed.append(submission)
                continue
            try:
                pull = await self.publisher.status(submission.pull.number)
            except Exception:
                logger.warning(
                    "[skills] could not read pull request #%s of %r", submission.pull.number, name, exc_info=True
                )
                continue
            if pull == submission.pull:
                continue
            updated = replace(submission, pull=pull, updated_at=now_utc())
            if pull.state == "merged":
                if await self._merged(tenant_id, user_id, updated, seen_merged=False):
                    changed.append(updated)
                else:
                    await self._record_state(tenant_id, user_id, updated)
            elif await self._record_state(tenant_id, user_id, updated):
                changed.append(updated)
        return changed

    @staticmethod
    def _current_row(view: ReadView, tenant_id: str, user_id: str, submission: Submission) -> dict[str, Any] | None:
        """The stored row of ``submission``; ``None`` when it was dropped or published again since it was read."""
        row = view.get(SUBMISSIONS, (tenant_id, user_id, submission.name))
        if row is None or (str(row["revision"]), int(row["number"])) != (submission.revision, submission.pull.number):
            return None
        return row

    async def _record_state(self, tenant_id: str, user_id: str, submission: Submission) -> bool:
        """Store the pull request's new state; ``False`` when the row is no longer this submission's."""

        def write(txn: WriteView) -> bool:
            row = self._current_row(txn, tenant_id, user_id, submission)
            if row is None:
                return False
            pull = submission.pull
            state = {"state": pull.state, "url": pull.url, "updated_at": submission.updated_at}
            txn.put(SUBMISSIONS, (tenant_id, user_id, submission.name), {**row, **state})
            return True

        return await self.db.awrite(write, SUBMISSIONS.module_id, replicate=Context(tenant_id))

    async def _merged(self, tenant_id: str, user_id: str, submission: Submission, *, seen_merged: bool) -> bool:
        """Settle a merged submission; ``False`` while the mirror does not hold the merged skill yet,
        or when the author published again meanwhile (the next refresh reads that submission).

        A ``version`` is held once the mirror's version has moved past the one it was proposed
        against, or, when an earlier refresh already saw it merged and the mirror was synced since,
        as is: a merge that changed nothing leaves the version where it was. A ``publish`` waits for
        the mirror to hold the name; if the mirror names someone else as its author, the name is not
        the publisher's, and their personal copy is left alone. A personal skill edited since it was
        first published stays, now as a copy of the version just mirrored, whatever it was forked from.
        """
        skill = await self.company.get(tenant_id, submission.name)
        if skill is None:
            return False
        if submission.base_version is not None and skill.version <= submission.base_version and not seen_merged:
            return False
        if submission.kind == "publish" and skill.author not in (None, user_id):
            logger.warning(
                "[skills] %r merged for %s, but the mirror names another author; leaving their copy",
                submission.name,
                user_id,
            )

            def drop(txn: WriteView) -> bool:
                if self._current_row(txn, tenant_id, user_id, submission) is None:
                    return False
                return txn.delete(SUBMISSIONS, (tenant_id, user_id, submission.name))

            return await self.db.awrite(drop, SUBMISSIONS.module_id, replicate=Context(tenant_id))
        if submission.kind == "publish" and skill.author is None:
            await self.company.set_author(tenant_id, submission.name, user_id)
        if skill.tier == "contrib":
            await self.company.add(tenant_id, user_id, submission.name)

        def write(txn: WriteView) -> tuple[bool, bool]:
            if self._current_row(txn, tenant_id, user_id, submission) is None:
                return False, False
            key = (tenant_id, user_id, submission.name)
            personal = txn.get(PERSONAL_SKILLS, key)
            retired = personal is not None and personal["revision"] == submission.revision
            if retired:
                retire_row(txn, *key)
            elif personal is not None and submission.kind == "publish":
                source = {k: v for k, v in (personal.get("source") or {}).items() if k not in SOURCE_LINK}
                txn.put(PERSONAL_SKILLS, key, {**personal, "source": {**source, "company_version": skill.version}})
            txn.delete(SUBMISSIONS, key)
            return True, retired

        settled, retired = await self.db.awrite(write, SUBMISSIONS.module_id, replicate=Context(tenant_id))
        if retired:
            await self.service.store.collect()
        return settled

    @staticmethod
    def _row(submission: Submission) -> dict[str, Any]:
        return {
            "kind": submission.kind,
            "revision": submission.revision,
            "base_version": submission.base_version,
            "notes": submission.notes,
            "url": submission.pull.url,
            "number": submission.pull.number,
            "state": submission.pull.state,
            "updated_at": submission.updated_at or now_utc(),
        }

    @staticmethod
    def _submission(name: str, row: Mapping[str, Any]) -> Submission:
        pull = PullRequest(int(row["number"]), str(row["url"]), row["state"])
        base = row.get("base_version")
        notes = str(row.get("notes", ""))
        base_version = None if base is None else int(base)
        return Submission(name, row["kind"], str(row["revision"]), notes, pull, base_version, row.get("updated_at"))


__all__ = [
    "BLOCKING_STATES",
    "FOLLOWED_STATES",
    "MAX_PUBLISHED_DESCRIPTION_CHARS",
    "OPEN_STATES",
    "MergedNotMirrored",
    "NotPublishable",
    "PublishRule",
    "RESERVED_NAME_WORDS",
    "NothingToSubmit",
    "PublishFailed",
    "PullRequest",
    "RunsCode",
    "SkillPublisher",
    "Submission",
    "SubmissionKind",
    "SubmissionState",
    "Submissions",
    "refuse_unpublishable",
]
