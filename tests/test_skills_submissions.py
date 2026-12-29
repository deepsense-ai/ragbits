"""Publishing a personal skill, and new versions of a company one, as pull requests with a status.

A fake :class:`SkillPublisher` stands in for GitHub: ``propose`` opens a numbered pull request and
``status`` reports whatever state the test set for it.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest
from rb2.core.files import DatabaseFileStorage, LocalDirectoryFileStorage
from rb2.skills import SkillService, skills
from rb2.skills.bundle import SKILL_FILE, SkillError
from rb2.skills.company import CompanySkills, MirroredSkill, NameTaken, NoSuchSkill, NotAuthor
from rb2.skills.copies import Copies, Sync
from rb2.skills.store import InReview, SkillAlreadyExists
from rb2.skills.submissions import (
    NothingToSubmit,
    NotPublishable,
    PublishFailed,
    PullRequest,
    RunsCode,
    Submissions,
    SubmissionState,
)

SKILL_MD = b"---\ndescription: Reviews a pull request\n---\n\nRead the diff.\n"
FILES = {SKILL_FILE: SKILL_MD, "references/checklist.md": b"- tests"}


class FakePublisher:
    def __init__(self) -> None:
        self.proposed: list[dict] = []
        self.states: dict[int, SubmissionState] = {}
        self.fail = False

    async def propose(
        self,
        name: str,
        files: Mapping[str, bytes],
        *,
        author: str,
        kind: Literal["publish", "version"],
        notes: str,
        author_email: str | None = None,
    ) -> PullRequest:
        if self.fail:
            raise RuntimeError("GitHub is down")
        number = len(self.proposed) + 1
        self.proposed.append(
            {"name": name, "files": dict(files), "author": author, "kind": kind, "notes": notes, "email": author_email}
        )
        self.states[number] = "open"
        return PullRequest(number, f"https://github.test/contrib/pull/{number}", "open")

    async def status(self, number: int) -> PullRequest:
        return PullRequest(number, f"https://github.test/contrib/pull/{number}", self.states[number])


@pytest.fixture(params=["database", "directory"])
def files(request, db, tmp_path: Path):
    return DatabaseFileStorage(db) if request.param == "database" else LocalDirectoryFileStorage(tmp_path / "f")


@pytest.fixture
def service(db, files) -> SkillService:
    return SkillService(db, files)


@pytest.fixture
def company(service: SkillService) -> CompanySkills:
    return CompanySkills(service)


@pytest.fixture
def publisher() -> FakePublisher:
    return FakePublisher()


@pytest.fixture
def submissions(service: SkillService, company: CompanySkills, publisher: FakePublisher) -> Submissions:
    return Submissions(service, company, publisher)


async def merge(company: CompanySkills, publisher: FakePublisher, tenant: str, number: int, files: dict) -> None:
    publisher.states[number] = "merged"
    await company.sync(tenant, "contrib", f"m{number}", [MirroredSkill("review", files, "skills/review")])


async def test_publish_opens_pr_and_records_in_review(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    record = await service.import_files(tenant, "alice", "review", FILES)

    submission = await submissions.publish(
        tenant, "alice", "review", notes="please review", author_email="alice@example.com"
    )

    assert publisher.proposed == [
        {
            "name": "review",
            "files": FILES,
            "author": "alice",
            "kind": "publish",
            "notes": "please review",
            "email": "alice@example.com",
        }
    ]
    assert (submission.kind, submission.revision, submission.notes) == ("publish", record.revision, "please review")
    assert submission.pull.state == "open" and submission.pull.number == 1
    assert await submissions.for_user(tenant, "alice") == {"review": submission}
    assert await submissions.for_user(tenant, "bob") == {}


async def test_publish_refused_for_unknown_skill(submissions: Submissions, tenant: str) -> None:
    with pytest.raises(NoSuchSkill):
        await submissions.publish(tenant, "alice", "review")


async def test_publish_refused_for_executable_skill(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", {**FILES, "scripts/run.sh": b"echo hi"})

    with pytest.raises(SkillError, match="script"):
        await submissions.publish(tenant, "alice", "review")
    assert publisher.proposed == []


async def test_publish_refused_when_another_author_has_name(
    submissions: Submissions, service: SkillService, company: CompanySkills, tenant: str
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "bob")
    await service.import_files(tenant, "alice", "review", {**FILES, "references/checklist.md": b"- lint"})

    with pytest.raises(NameTaken):
        await submissions.publish(tenant, "alice", "review")


@pytest.mark.parametrize("state", ["open", "changes_requested", "checks_failed"])
async def test_author_publishes_again_into_their_open_pr(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str, state: SubmissionState
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await service.import_files(tenant, "bob", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = state
    await submissions.refresh(tenant)
    fixed = {**FILES, "references/checklist.md": b"- tests\n- lint"}
    record = await service.import_files(tenant, "alice", "review", fixed, replace_existing=True)

    assert await submissions.check(tenant, "alice", "review") == "publish"
    again = await submissions.publish(tenant, "alice", "review", notes="fixed the checks")

    assert len(publisher.proposed) == 2 and publisher.proposed[1]["files"] == fixed
    assert (again.revision, again.notes, again.pull.state) == (record.revision, "fixed the checks", "open")
    assert await submissions.for_user(tenant, "alice") == {"review": again}
    with pytest.raises(NameTaken):
        await submissions.publish(tenant, "bob", "review")
    assert len(publisher.proposed) == 2


async def test_publish_refused_while_someone_else_has_the_name_in_review(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await service.import_files(tenant, "bob", "review", FILES)
    await submissions.publish(tenant, "alice", "review")

    with pytest.raises(NameTaken):
        await submissions.check(tenant, "bob", "review")
    with pytest.raises(NameTaken):
        await submissions.publish(tenant, "bob", "review")
    assert len(publisher.proposed) == 1
    publisher.states[1] = "closed"
    await submissions.refresh(tenant)
    assert await submissions.check(tenant, "bob", "review") == "publish"


async def test_publish_refused_when_someone_else_opened_the_name_meanwhile(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await service.import_files(tenant, "bob", "review", FILES)
    propose = publisher.propose

    async def racing(name: str, files: Mapping[str, bytes], **options) -> PullRequest:
        publisher.propose = propose
        await submissions.publish(tenant, "alice", "review")
        return await propose(name, files, **options)

    publisher.propose = racing

    with pytest.raises(NameTaken):
        await submissions.publish(tenant, "bob", "review")
    assert await submissions.for_user(tenant, "bob") == {}
    assert set(await submissions.for_user(tenant, "alice")) == {"review"}


async def test_new_version_refused_when_nothing_changed(
    submissions: Submissions, company: CompanySkills, publisher: FakePublisher, tenant: str
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")

    with pytest.raises(SkillError, match="nothing changed"):
        await submissions.publish(tenant, "alice", "review")
    assert publisher.proposed == []


async def test_publisher_failure_records_nothing(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    publisher.fail = True

    with pytest.raises(PublishFailed) as failure:
        await submissions.publish(tenant, "alice", "review")

    assert str(failure.value) == "could not open the pull request: RuntimeError"
    assert await submissions.for_user(tenant, "alice") == {}
    publisher.fail = False
    assert (await submissions.publish(tenant, "alice", "review")).pull.number == 1


async def test_merge_moves_personal_to_added_company_and_records_author(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    await merge(company, publisher, tenant, 1, FILES)

    changed = await submissions.refresh(tenant)

    assert [(s.name, s.pull.state) for s in changed] == [("review", "merged")]
    assert (await company.get(tenant, "review")).author == "alice"
    assert await company.added_names(tenant, "alice") == {"review"}
    assert await service.get(tenant, "alice", "review") is None
    assert await submissions.for_user(tenant, "alice") == {}


async def test_merge_waits_for_the_skill_to_be_mirrored(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "merged"

    assert await submissions.refresh(tenant) == []
    assert await submissions.refresh(tenant) == []
    assert (await submissions.for_user(tenant, "alice"))["review"].pull.state == "merged"
    assert await service.get(tenant, "alice", "review") is not None
    with pytest.raises(SkillAlreadyExists):
        await submissions.publish(tenant, "alice", "review")


async def test_merge_keeps_personal_edited_since_submission(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    edited = await service.import_files(tenant, "alice", "review", {**FILES, "references/checklist.md": b"- lint"})
    await merge(company, publisher, tenant, 1, FILES)

    await submissions.refresh(tenant)

    assert (await service.get(tenant, "alice", "review")).revision == edited.revision
    assert (await company.get(tenant, "review")).author == "alice"
    assert await submissions.for_user(tenant, "alice") == {}


async def test_closed_pr_shows_not_accepted_and_keeps_personal(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "closed"

    changed = await submissions.refresh(tenant)

    assert [s.pull.state for s in changed] == ["closed"]
    assert (await submissions.for_user(tenant, "alice"))["review"].pull.state == "closed"
    assert await service.get(tenant, "alice", "review") is not None
    assert (await submissions.publish(tenant, "alice", "review")).pull.number == 2


async def test_deleting_the_skill_drops_its_not_accepted_submission(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "closed"
    await submissions.refresh(tenant)

    await service.delete(tenant, "alice", "review")

    assert await submissions.for_user(tenant, "alice") == {}


@pytest.mark.parametrize("reopened", [True, False])
async def test_closed_pr_merged_later_settles(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
    reopened: bool,
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "closed"
    await submissions.refresh(tenant)
    if reopened:
        publisher.states[1] = "open"
        assert [s.pull.state for s in await submissions.refresh(tenant)] == ["open"]
        assert (await submissions.for_user(tenant, "alice"))["review"].pull.state == "open"

    await merge(company, publisher, tenant, 1, FILES)

    assert [s.pull.state for s in await submissions.refresh(tenant)] == ["merged"]
    assert (await company.get(tenant, "review")).author == "alice"
    assert await service.get(tenant, "alice", "review") is None
    assert await submissions.for_user(tenant, "alice") == {}


async def test_refresh_skips_a_failing_status_and_checks_the_rest(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await service.import_files(tenant, "bob", "deploy", FILES)
    await submissions.publish(tenant, "alice", "review")
    await submissions.publish(tenant, "bob", "deploy")
    del publisher.states[1]
    publisher.states[2] = "closed"

    changed = await submissions.refresh(tenant)

    assert [s.name for s in changed] == ["deploy"]


async def test_edit_makes_a_working_copy_for_the_author_only(
    submissions: Submissions, service: SkillService, company: CompanySkills, tenant: str
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")

    record = await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")

    assert record.user_id == "alice"
    assert await service.export_files(tenant, "alice", "review") == FILES
    with pytest.raises(SkillAlreadyExists):
        await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")
    with pytest.raises(NotAuthor):
        await Copies(submissions.service, submissions.company).edit(tenant, "bob", "review")
    assert await service.get(tenant, "bob", "review") is None


async def test_author_publishes_new_version_as_version_kind(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")
    changed = {**FILES, "references/checklist.md": b"- lint"}
    await service.import_files(tenant, "alice", "review", changed)

    submission = await submissions.publish(tenant, "alice", "review")

    assert submission.kind == "version"
    assert publisher.proposed[0]["kind"] == "version" and publisher.proposed[0]["files"] == changed
    await merge(company, publisher, tenant, 1, changed)
    await submissions.refresh(tenant)
    assert (await company.get(tenant, "review")).version == 2
    assert await service.get(tenant, "alice", "review") is None
    assert await submissions.for_user(tenant, "alice") == {}


async def test_version_merge_waits_until_the_mirror_advances(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")
    changed = {**FILES, "references/checklist.md": b"- lint"}
    await service.import_files(tenant, "alice", "review", changed)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "merged"

    assert await submissions.refresh(tenant) == []
    assert (await submissions.for_user(tenant, "alice"))["review"].pull.state == "merged"
    assert await service.export_files(tenant, "alice", "review") == changed

    await company.sync(tenant, "contrib", "c2", [MirroredSkill("review", changed, "skills/review")])
    assert [s.pull.state for s in await submissions.refresh(tenant)] == ["merged"]
    assert await service.get(tenant, "alice", "review") is None


async def test_version_merged_without_a_change_settles_on_the_next_refresh(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")
    await service.import_files(tenant, "alice", "review", {**FILES, "references/checklist.md": b"- lint"})
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "merged"
    assert await submissions.refresh(tenant) == []
    await service.delete(tenant, "alice", "review")

    assert [s.pull.state for s in await submissions.refresh(tenant)] == ["merged"]
    assert await submissions.for_user(tenant, "alice") == {}
    assert (await company.get(tenant, "review")).version == 1
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")
    await service.import_files(tenant, "alice", "review", {**FILES, "references/checklist.md": b"- docs"})
    assert (await submissions.publish(tenant, "alice", "review")).pull.number == 2


async def test_merged_core_publish_settles_without_an_add(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    added: list[str] = []

    async def add(tenant_id: str, user_id: str, name: str) -> None:
        added.append(name)

    monkeypatch.setattr(company, "add", add)
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "merged"
    await company.sync(tenant, "core", "k1", [MirroredSkill("review", FILES, "skills/review")])

    assert [s.pull.state for s in await submissions.refresh(tenant)] == ["merged"]
    assert added == []
    assert (await company.get(tenant, "review")).author == "alice"
    assert await service.get(tenant, "alice", "review") is None


async def test_merged_publish_of_a_name_another_author_holds_keeps_the_copy(
    submissions: Submissions,
    service: SkillService,
    company: CompanySkills,
    publisher: FakePublisher,
    tenant: str,
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "merged"
    await company.sync(tenant, "core", "k1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "bob")

    assert [s.pull.state for s in await submissions.refresh(tenant)] == ["merged"]
    assert (await company.get(tenant, "review")).author == "bob"
    assert await service.get(tenant, "alice", "review") is not None
    assert await submissions.for_user(tenant, "alice") == {}
    assert await company.added_names(tenant, "alice") == {"review"}


async def test_skills_publishing_needs_a_publisher(db, publisher: FakePublisher) -> None:
    off = skills(files=lambda _db: DatabaseFileStorage(_db))
    on = skills(files=lambda _db: DatabaseFileStorage(_db), publisher=publisher)

    assert not off.publishing_enabled and on.publishing_enabled
    with pytest.raises(SkillError):
        off.submissions_for(db)
    assert on.submissions_for(db).publisher is publisher


@pytest.mark.parametrize(
    ("name", "skill_md", "reason"),
    [
        ("review", b"---\ndescription: " + b"x" * 1025 + b"\n---\n\nRead.\n", "1025 characters"),
        ("pr_review", SKILL_MD, "no `_` in a name"),
        ("pr--review", SKILL_MD, "no `--` in a name"),
        ("claude-review", SKILL_MD, "no 'claude' in a name"),
        ("anthropic-notes", SKILL_MD, "no 'anthropic' in a name"),
    ],
)
async def test_publish_refuses_what_the_company_repos_refuse_before_a_pull_request_opens(
    submissions: Submissions,
    service: SkillService,
    publisher: FakePublisher,
    tenant: str,
    name: str,
    skill_md: bytes,
    reason: str,
) -> None:
    await service.import_files(tenant, "alice", name, {SKILL_FILE: skill_md})

    with pytest.raises(SkillError, match=reason) as refused:
        await submissions.publish(tenant, "alice", name)
    assert type(refused.value) is NotPublishable
    assert publisher.proposed == []
    assert await service.get(tenant, "alice", name) is not None


async def test_publish_takes_a_description_of_exactly_1024_characters(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(
        tenant, "alice", "review", {SKILL_FILE: b"---\ndescription: " + b"x" * 1024 + b"\n---\n\nRead.\n"}
    )

    await submissions.publish(tenant, "alice", "review")
    assert [p["name"] for p in publisher.proposed] == ["review"]


async def test_a_skill_cannot_be_deleted_while_its_pull_request_is_open_or_waits_for_fixes(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")

    for state in ("open", "changes_requested", "checks_failed"):
        publisher.states[1] = state
        await submissions.refresh(tenant)
        with pytest.raises(InReview, match="after the review ends"):
            await service.delete(tenant, "alice", "review")
        assert await service.get(tenant, "alice", "review") is not None

    publisher.states[1] = "closed"
    await submissions.refresh(tenant)
    assert await service.delete(tenant, "alice", "review") is True
    assert await submissions.for_user(tenant, "alice") == {}


async def test_a_copy_of_a_marketplace_skill_can_be_deleted(
    submissions: Submissions, service: SkillService, company: CompanySkills, tenant: str
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "review")

    assert await service.delete(tenant, "alice", "review") is True
    assert await company.get(tenant, "review") is not None


async def test_check_names_the_kind_or_refuses_as_publish_would_and_opens_nothing(
    submissions: Submissions, service: SkillService, company: CompanySkills, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    assert await submissions.check(tenant, "alice", "review") == "publish"

    await service.import_files(tenant, "alice", "runner", {**FILES, "scripts/run.sh": b"echo hi"})
    with pytest.raises(RunsCode):
        await submissions.check(tenant, "alice", "runner")

    await company.sync(tenant, "contrib", "c1", [MirroredSkill("mine", FILES, "skills/mine")])
    await company.set_author(tenant, "mine", "alice")
    await Copies(submissions.service, submissions.company).edit(tenant, "alice", "mine")
    with pytest.raises(NothingToSubmit):
        await submissions.check(tenant, "alice", "mine")
    assert publisher.proposed == []


async def test_a_submission_carries_when_it_was_opened_and_when_its_state_last_changed(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str
) -> None:
    await service.import_files(tenant, "alice", "review", FILES)
    opened = await submissions.publish(tenant, "alice", "review")
    assert opened.updated_at is not None
    assert (await submissions.for_user(tenant, "alice"))["review"].updated_at == opened.updated_at

    assert await submissions.refresh(tenant) == []
    assert (await submissions.for_user(tenant, "alice"))["review"].updated_at == opened.updated_at

    publisher.states[1] = "changes_requested"
    [changed] = await submissions.refresh(tenant)
    assert changed.updated_at is not None and changed.updated_at > opened.updated_at
    assert (await submissions.for_user(tenant, "alice"))["review"].updated_at == changed.updated_at


async def test_a_publish_that_a_rename_overtakes_writes_no_submission_and_logs_the_pull_request(
    submissions: Submissions,
    service: SkillService,
    publisher: FakePublisher,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await service.import_files(tenant, "alice", "review", {SKILL_FILE: SKILL_MD})
    propose = publisher.propose

    async def renamed_meanwhile(name, files, **kwargs):
        pull = await propose(name, files, **kwargs)
        await service.rename(tenant, "alice", "review", "audit")
        return pull

    monkeypatch.setattr(publisher, "propose", renamed_meanwhile)
    with caplog.at_level("WARNING", logger="serve"), pytest.raises(SkillError, match="changed"):
        await submissions.publish(tenant, "alice", "review")
    assert await submissions.for_user(tenant, "alice") == {}
    assert "#1" in caplog.text and "https://github.test/contrib/pull/1" in caplog.text


async def test_a_publish_that_a_save_overtakes_writes_no_submission(
    submissions: Submissions, service: SkillService, publisher: FakePublisher, tenant: str, monkeypatch
) -> None:
    await service.import_files(tenant, "alice", "review", {SKILL_FILE: SKILL_MD})
    propose = publisher.propose

    async def saved_meanwhile(name, files, **kwargs):
        pull = await propose(name, files, **kwargs)
        await service.write_skill_md(tenant, "alice", "review", SKILL_MD + b"More.\n")
        return pull

    monkeypatch.setattr(publisher, "propose", saved_meanwhile)
    with pytest.raises(SkillError, match="changed"):
        await submissions.publish(tenant, "alice", "review")
    assert await submissions.for_user(tenant, "alice") == {}


def test_the_names_that_moved_still_import_from_their_old_modules() -> None:
    from rb2.skills import company, service, store, submissions

    assert submissions.OPEN_STATES is store.OPEN_STATES and "OPEN_STATES" in submissions.__all__
    assert submissions.BLOCKING_STATES is store.BLOCKING_STATES and "BLOCKING_STATES" in submissions.__all__
    assert company.NameTaken is service.NameTaken
    assert issubclass(company.NameTaken, SkillError)


class RacingPublisher(FakePublisher):
    """Runs ``meanwhile`` once while GitHub is read, as an author acting during a poll does."""

    meanwhile = None

    async def status(self, number: int) -> PullRequest:
        pull = await super().status(number)
        if self.meanwhile is not None:
            act, self.meanwhile = self.meanwhile, None
            await act()
        return pull


@pytest.mark.parametrize("state", ["checks_failed", "merged"])
async def test_refresh_leaves_a_submission_published_again_meanwhile(
    service: SkillService, company: CompanySkills, tenant: str, state: SubmissionState
) -> None:
    publisher = RacingPublisher()
    submissions = Submissions(service, company, publisher)
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review", notes="first")
    publisher.states[1] = state

    async def publish_again() -> None:
        await service.import_files(tenant, "alice", "review", {**FILES, "references/checklist.md": b"- lint"})
        await submissions.publish(tenant, "alice", "review", notes="second")

    publisher.meanwhile = publish_again

    assert await submissions.refresh(tenant) == []

    kept = (await submissions.for_user(tenant, "alice"))["review"]
    personal = await service.get(tenant, "alice", "review")
    assert personal is not None
    assert (kept.revision, kept.notes, kept.pull.number, kept.pull.state) == (personal.revision, "second", 2, "open")


async def test_refresh_does_not_bring_back_the_submission_of_a_skill_deleted_meanwhile(
    service: SkillService, company: CompanySkills, tenant: str
) -> None:
    publisher = RacingPublisher()
    submissions = Submissions(service, company, publisher)
    await service.import_files(tenant, "alice", "review", FILES)
    await submissions.publish(tenant, "alice", "review")
    publisher.states[1] = "closed"
    await submissions.refresh(tenant)
    publisher.states[1] = "open"

    async def delete() -> None:
        await service.delete(tenant, "alice", "review")

    publisher.meanwhile = delete

    assert await submissions.refresh(tenant) == []
    assert await submissions.for_user(tenant, "alice") == {}


async def test_a_published_fork_edited_since_becomes_a_copy_of_its_own_company_skill(
    submissions: Submissions, service: SkillService, company: CompanySkills, publisher: FakePublisher, tenant: str
) -> None:
    for version in range(1, 6):
        files = {**FILES, "v.md": str(version).encode()}
        await company.sync(tenant, "core", f"o{version}", [MirroredSkill("orig", files, "skills/orig")])
    copies = Copies(service, company)
    await copies.fork_company(tenant, "alice", "orig", "review")
    submitted = await service.export_files(tenant, "alice", "review")
    assert submitted is not None
    await submissions.publish(tenant, "alice", "review")
    await service.import_files(tenant, "alice", "review", {**submitted, "mine.md": b"mine"}, source={"kind": "editor"})
    await merge(company, publisher, tenant, 1, submitted)
    await submissions.refresh(tenant)

    async def sync():
        return (await copies.sync_states(tenant, "alice", await service.list(tenant, "alice")))["review"]

    assert await sync() == Sync("personal_ahead", 1, 1)
    await merge(company, publisher, tenant, 1, {**submitted, "theirs.md": b"theirs"})
    assert await sync() == Sync("both_changed", 1, 2)


async def test_a_forks_version_is_not_taken_for_its_own_company_skills(
    service: SkillService, company: CompanySkills, tenant: str
) -> None:
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", FILES, "skills/review")])
    await company.set_author(tenant, "review", "alice")
    source = {"kind": "fork", "from": "orig", "from_namespace": "company", "company_version": 5}
    await service.import_files(tenant, "alice", "review", {**FILES, "mine.md": b"mine"}, source=source)

    states = await Copies(service, company).sync_states(tenant, "alice", await service.list(tenant, "alice"))

    assert states == {"review": Sync("personal_ahead", None, 1)}
