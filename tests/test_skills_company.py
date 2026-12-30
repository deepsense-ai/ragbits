"""Company skills: a mirror of the company's skill repos, ``core`` for everyone and ``contrib`` on request.

Each sync replaces one tier's mirror with what that repo's ``main`` holds: new skills are stored
under :data:`COMPANY_OWNER`, unchanged ones are left alone, changed ones get a new revision and
missing ones are retired along with every add of them.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from rb2.core.files import DatabaseFileStorage, LocalDirectoryFileStorage
from rb2.skills import SkillService
from rb2.skills.bundle import SKILL_FILE
from rb2.skills.company import CompanySkills, MirroredSkill, NotPublished
from rb2.skills.store import COMPANY_OWNER

SKILL_MD = b"---\ndescription: Reviews a pull request\n---\n\nRead the diff.\n"


@pytest.fixture(params=["database", "directory"])
def files(request, db, tmp_path: Path):
    return DatabaseFileStorage(db) if request.param == "database" else LocalDirectoryFileStorage(tmp_path / "f")


@pytest.fixture
def company(db, files) -> CompanySkills:
    return CompanySkills(SkillService(db, files))


def mirrored(name: str = "review", body: bytes = SKILL_MD) -> MirroredSkill:
    return MirroredSkill(name, {SKILL_FILE: body, "references/checklist.md": b"- tests"}, f"skills/{name}")


async def test_sync_mirrors_new_skills(company, tenant: str) -> None:
    result = await company.sync(tenant, "core", "c1", [mirrored("review"), mirrored("deploy")])

    assert sorted(result.added) == ["deploy", "review"] and not result.changed and not result.removed
    review = await company.get(tenant, "review")
    assert review.record.user_id == COMPANY_OWNER
    assert (review.tier, review.commit, review.version, review.author) == ("core", "c1", 1, None)
    assert await company.export(tenant, "review") == dict(mirrored("review").files)


async def test_sync_keeps_revision_and_version_when_files_unchanged(company, tenant: str) -> None:
    await company.sync(tenant, "core", "c1", [mirrored()])
    before = await company.get(tenant, "review")

    result = await company.sync(tenant, "core", "c2", [mirrored()])

    after = await company.get(tenant, "review")
    assert result.added == result.changed == result.removed == ()
    assert after.record.revision == before.record.revision and after.version == 1


async def test_sync_new_revision_bumps_version(company, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored()])
    await company.set_author(tenant, "review", "alice")

    result = await company.sync(tenant, "contrib", "c2", [mirrored(body=SKILL_MD + b"Run the tests.\n")])

    skill = await company.get(tenant, "review")
    assert result.changed == ("review",)
    assert (skill.version, skill.commit, skill.author) == (2, "c2", "alice")
    assert (await company.export(tenant, "review"))[SKILL_FILE].endswith(b"Run the tests.\n")


async def test_sync_removes_missing_skill_and_its_adds(company, files, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored("review"), mirrored("deploy")])
    await company.add(tenant, "bob", "review")

    result = await company.sync(tenant, "contrib", "c2", [mirrored("deploy")])

    assert result.removed == ("review",)
    assert await company.get(tenant, "review") is None
    assert await company.added_names(tenant, "bob") == set()
    assert not [ref for ref in await files.list(tenant, COMPANY_OWNER) if "/review/" in ref.key]


async def test_sync_of_one_tier_leaves_the_other_tier_alone(company, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored("deploy")])

    result = await company.sync(tenant, "core", "k1", [])

    assert result.removed == ()
    assert await company.get(tenant, "deploy") is not None


async def test_core_wins_a_name_clash_with_contrib(company, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored("review", SKILL_MD + b"Contrib.\n")])
    await company.add(tenant, "bob", "review")

    core = await company.sync(tenant, "core", "k1", [mirrored("review", SKILL_MD + b"Core.\n")])
    contrib = await company.sync(tenant, "contrib", "c2", [mirrored("review", SKILL_MD + b"Contrib.\n")])

    skill = await company.get(tenant, "review")
    assert core.clashes == ("review",) and contrib.clashes == ("review",) and not contrib.removed
    assert skill.tier == "core" and skill.record.body.endswith("Core.")
    assert await company.added_names(tenant, "alice") == {"review"}
    assert await company.remove(tenant, "bob", "review") is False


async def test_core_skills_are_added_for_everyone(company, tenant: str, tenant2: str) -> None:
    await company.sync(tenant, "core", "k1", [mirrored("review")])
    await company.sync(tenant, "contrib", "c1", [mirrored("deploy")])

    assert await company.added_names(tenant, "anyone") == {"review"}
    assert await company.added_names(tenant2, "anyone") == set()
    assert sorted(skill.record.name for skill in await company.list(tenant)) == ["deploy", "review"]


async def test_add_contrib_and_remove(company, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored("deploy")])

    await company.add(tenant, "bob", "deploy")
    assert await company.added_names(tenant, "bob") == {"deploy"}

    assert await company.remove(tenant, "bob", "deploy") is True
    assert await company.remove(tenant, "bob", "deploy") is False
    assert await company.added_names(tenant, "bob") == set()


async def test_add_counts_is_how_many_people_have_each_skill_now(company, tenant: str, tenant2: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored("deploy"), mirrored("review")])

    await company.add(tenant, "alice", "deploy")
    await company.add(tenant, "bob", "deploy")
    assert (await company.add_counts(tenant))["deploy"] == 2

    await company.add(tenant, "bob", "deploy")
    assert (await company.add_counts(tenant))["deploy"] == 2

    await company.remove(tenant, "bob", "deploy")
    counts = await company.add_counts(tenant)
    assert (counts["deploy"], counts["review"]) == (1, 0)
    assert (await company.add_counts(tenant2))["deploy"] == 0


@pytest.mark.parametrize("name", ["review", "unknown"])
async def test_add_core_or_unknown_raises_not_published(company, tenant: str, name: str) -> None:
    await company.sync(tenant, "core", "k1", [mirrored("review")])

    with pytest.raises(NotPublished):
        await company.add(tenant, "bob", name)


async def test_set_author_of_unknown_name_raises_not_published(company, tenant: str) -> None:
    with pytest.raises(NotPublished):
        await company.set_author(tenant, "review", "alice")


async def test_sync_skips_an_unparseable_skill_and_mirrors_the_rest(company, tenant: str) -> None:
    broken = MirroredSkill("broken", {"README.md": b"no SKILL.md here"}, "skills/broken")

    result = await company.sync(tenant, "contrib", "c1", [broken, mirrored("deploy")])

    assert result.added == ("deploy",)
    assert await company.get(tenant, "broken") is None


async def test_sync_stores_the_source_url_with_a_new_or_changed_skill(company, tenant: str) -> None:
    url = "https://github.test/skills/tree/c1/review"
    await company.sync(tenant, "contrib", "c1", [MirroredSkill("review", mirrored().files, "review", url=url)])
    assert (await company.get(tenant, "review")).url == url

    await company.sync(tenant, "contrib", "c2", [mirrored("deploy")])
    assert (await company.get(tenant, "deploy")).url is None


async def test_sync_stores_when_the_skill_last_changed_in_the_repo(company, tenant: str) -> None:
    monday, tuesday = datetime(2026, 12, 14, 9, tzinfo=timezone.utc), datetime(2026, 12, 15, 9, tzinfo=timezone.utc)
    await company.sync(tenant, "contrib", "c1", [replace(mirrored(), updated_at=monday)])
    assert (await company.get(tenant, "review")).updated_at == monday

    changed = replace(mirrored(body=SKILL_MD + b"Run the tests.\n"), updated_at=tuesday)
    await company.sync(tenant, "contrib", "c2", [changed])
    assert (await company.get(tenant, "review")).updated_at == tuesday


async def test_sync_fills_the_repo_date_of_an_unchanged_skill_without_a_new_version(company, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored()])
    before = await company.get(tenant, "review")
    assert before.updated_at is None

    monday = datetime(2026, 12, 14, 9, tzinfo=timezone.utc)
    result = await company.sync(tenant, "contrib", "c2", [replace(mirrored(), updated_at=monday)])

    after = await company.get(tenant, "review")
    assert result.added == result.changed == ()
    assert after.updated_at == monday
    assert (after.version, after.commit, after.synced_at) == (before.version, before.commit, before.synced_at)


async def test_sync_without_a_repo_date_keeps_the_stored_one(company, tenant: str) -> None:
    monday = datetime(2026, 12, 14, 9, tzinfo=timezone.utc)
    await company.sync(tenant, "contrib", "c1", [replace(mirrored(), updated_at=monday)])

    await company.sync(tenant, "contrib", "c2", [mirrored()])
    assert (await company.get(tenant, "review")).updated_at == monday

    await company.sync(tenant, "contrib", "c3", [mirrored(body=SKILL_MD + b"Run the tests.\n")])
    skill = await company.get(tenant, "review")
    assert (skill.version, skill.updated_at) == (2, monday)


async def test_sync_fills_the_source_url_of_an_unchanged_skill_and_keeps_it(company, tenant: str) -> None:
    url = "https://github.test/skills/tree/main/review"
    await company.sync(tenant, "contrib", "c1", [mirrored()])

    result = await company.sync(tenant, "contrib", "c2", [replace(mirrored(), url=url)])
    await company.sync(tenant, "contrib", "c3", [mirrored()])

    skill = await company.get(tenant, "review")
    assert result.added == result.changed == ()
    assert (skill.url, skill.version, skill.commit) == (url, 1, "c1")


async def test_authored_lists_only_the_persons_own_skills(company, tenant: str) -> None:
    await company.sync(tenant, "contrib", "c1", [mirrored(), mirrored("deploy"), mirrored("lint")])
    await company.set_author(tenant, "review", "alice")
    await company.set_author(tenant, "deploy", "bob")

    assert [skill.record.name for skill in await company.authored(tenant, "alice")] == ["review"]
    assert await company.authored(tenant, "carol") == []
