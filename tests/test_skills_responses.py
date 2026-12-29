"""The typed company skill answers: the status an author sees, and the examples in ``fixtures/company_skills``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rb2.skills.bundle import FORMAT_VERSION
from rb2.skills.responses import CompanySkillResponse, CompanySkillsResponse, author_status
from rb2.skills.submissions import SubmissionKind, SubmissionState

EXAMPLES = Path(__file__).parent / "fixtures" / "company_skills"


def test_someone_elses_skill_is_published_whatever_the_caller_submitted() -> None:
    assert author_status(mine=False, state=None, kind=None) == "published"
    assert author_status(mine=False, state="closed", kind="publish") == "published"
    assert author_status(mine=False, state="open", kind="publish") == "published"


def test_the_authors_skill_with_nothing_open_is_published() -> None:
    assert author_status(mine=True, state=None, kind=None) == "published"


def test_an_open_new_version_is_in_review() -> None:
    assert author_status(mine=True, state="open", kind="version") == "in_review"


def test_a_new_version_a_reviewer_sent_back_is_changes_requested() -> None:
    assert author_status(mine=True, state="changes_requested", kind="version") == "changes_requested"


def test_a_closed_new_version_is_not_accepted() -> None:
    assert author_status(mine=True, state="closed", kind="version") == "not_accepted"
    assert author_status(mine=True, state="closed", kind="publish") == "not_accepted"


def test_a_first_publication_a_reviewer_sent_back_is_changes_requested() -> None:
    assert author_status(mine=True, state="changes_requested", kind="publish") == "changes_requested"


@pytest.mark.parametrize("kind", ["version", "publish"])
def test_a_submission_whose_checks_failed_is_checks_failed(kind: SubmissionKind) -> None:
    assert author_status(mine=True, state="checks_failed", kind=kind) == "checks_failed"


@pytest.mark.parametrize("state", ["open", "changes_requested", "checks_failed"])
def test_an_open_removal_is_removal_in_review(state: SubmissionState) -> None:
    assert author_status(mine=True, state=state, kind="remove") == "removal_in_review"


def test_a_closed_removal_leaves_the_skill_published() -> None:
    assert author_status(mine=True, state="closed", kind="remove") == "published"


def test_a_merge_the_mirror_has_not_caught_up_with_is_published() -> None:
    assert author_status(mine=True, state="merged", kind="version") == "published"


def _assert_same_keys(data: object, dumped: object) -> None:
    """The response models ignore unknown fields, so the examples are held to the models' exact fields here."""
    if isinstance(data, dict) and isinstance(dumped, dict):
        assert data.keys() == dumped.keys()
        for key, value in data.items():
            _assert_same_keys(value, dumped.get(key))
    elif isinstance(data, list) and isinstance(dumped, list):
        assert len(data) == len(dumped)
        for item, dumped_item in zip(data, dumped, strict=True):
            _assert_same_keys(item, dumped_item)


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.json")), ids=lambda path: path.stem)
def test_each_example_validates_and_its_status_follows_from_its_fields(path: Path) -> None:
    data = json.loads(path.read_text())
    example = CompanySkillResponse.model_validate(data)
    _assert_same_keys(data, example.model_dump(mode="json"))
    submission = example.submission
    assert example.status == author_status(
        mine=example.mine,
        state=None if submission is None else submission.state,
        kind=None if submission is None else submission.kind,
    )


def test_the_examples_together_make_a_company_listing() -> None:
    skills = [json.loads(path.read_text()) for path in sorted(EXAMPLES.glob("*.json"))]
    assert len(skills) >= 3
    listing = CompanySkillsResponse.model_validate({"format": FORMAT_VERSION, "skills": skills})
    assert {skill.tier for skill in listing.skills} == {"core", "contrib"}


def test_the_models_ignore_a_field_added_later() -> None:
    data = json.loads((EXAMPLES / "core_skill.json").read_text())
    data["rating"] = 5
    data["author"]["avatar_url"] = "https://example.com/a.png"
    assert CompanySkillResponse.model_validate(data).name == data["name"]
