"""The ``/api/skills`` routes: the caller's own skills, and only those.

Identity comes from the principal; a name rides the query or the body; a missing skill and
someone else's read the same. The import route is a trust boundary — a bundle is client-supplied
and its body ends up in a served agent's prompt — so most of what is asserted is what it refuses.
"""

from __future__ import annotations

import asyncio
import base64
import io
import zipfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rb2.core.extension import Extension, Policy, discover_extensions
from rb2.serve.app import build_fastapi_app
from rb2.skills import (
    FORMAT_VERSION,
    MAX_PERSONAL_SKILLS,
    MirroredSkill,
    PullRequest,
    SkillStore,
    Submission,
    Submissions,
    skills,
)
from rb2.skills.responses import CompanySkillsResponse, PublishCheckResponse, SubmissionResponse
from rb2.skills.store import SUBMISSIONS
from rb2.web import WebChannel

SKILL = '---\ndescription: When the user asks for money back.\nargument-hint: "[order]"\n---\n\nRefund order $0.\n'


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def zipped(name: str, files: dict[str, bytes], *, wrap: bool = True) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in files.items():
            archive.writestr(f"{name}/{path}" if wrap else path, data)
    return b64(buffer.getvalue())


def files_payload(name: str, files: dict[str, bytes]) -> dict:
    return {"name": name, "files": [{"path": path, "content_base64": b64(data)} for path, data in files.items()]}


@pytest.fixture
def app_factory(db_conn, tenant, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    shipped = tmp_path / "shipped"
    (shipped / "house_style").mkdir(parents=True)
    (shipped / "house_style" / "SKILL.md").write_text("---\ndescription: The house style.\n---\n\nBe brief.\n")
    (shipped / "house_style" / "examples.md").write_text("- short\n")
    extensions = discover_extensions()
    extensions["skills"] = skills(shipped)

    def make(user: str) -> TestClient:
        monkeypatch.setenv("RAGBITS_USER_ID", user)
        return TestClient(
            build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
        )

    return make


@pytest.fixture
def client(app_factory):
    with app_factory("alice") as c:
        yield c


def test_the_listing_shows_shipped_and_personal_with_mode_and_unavailable_parts(client):
    listing = client.get("/api/skills").json()
    assert listing["format"].startswith("claude-code-skills-")
    assert [(s["namespace"], s["name"]) for s in listing["skills"]] == [("shipped", "house_style")]
    assert listing["limits"]["max_personal_skills"] == MAX_PERSONAL_SKILLS

    created = client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["namespace"] == "personal" and body["name"] == "refund" and body["mode"] == "both"
    assert body["argument_hint"] == "[order]" and body["revision_number"] == 1 and body["source"] == {"kind": "upload"}

    listing = client.get("/api/skills").json()["skills"]
    assert [(s["namespace"], s["name"]) for s in listing] == [("shipped", "house_style"), ("personal", "refund")]


def test_a_zip_imports_export_returns_the_same_bytes_and_a_reimport_is_a_new_revision(client):
    files = {"SKILL.md": SKILL.encode(), "references/policy.md": b"# Policy\n", "scripts/run.sh": b"echo no\n"}
    created = client.post("/api/skills/import", json={"zip_base64": zipped("refund", files)})
    assert created.status_code == 201, created.text
    assert [f["path"] for f in created.json()["files"]] == ["references/policy.md", "scripts/run.sh"]
    assert [u["kind"] for u in created.json()["unavailable"]] == ["scripts"]

    exported = client.get("/api/skills/export", params={"name": "refund"})
    assert exported.status_code == 200
    assert exported.headers["content-type"] == "application/zip"
    assert exported.headers["content-disposition"] == 'attachment; filename="refund.zip"'
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == {f"refund/{p}": d for p, d in files.items()}

    again = client.post("/api/skills/import", json={"zip_base64": b64(exported.content)})
    assert again.status_code == 201 and again.json()["revision_number"] == 2


def test_a_zip_with_the_skill_file_at_the_root_needs_a_name(client):
    payload = {"zip_base64": zipped("x", {"SKILL.md": SKILL.encode()}, wrap=False)}
    assert client.post("/api/skills/import", json=payload).status_code == 422
    assert client.post("/api/skills/import", json={**payload, "name": "rooted"}).status_code == 201


def test_the_detail_route_returns_the_body_and_frontmatter_for_either_namespace(client):
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    personal = client.get("/api/skills/skill", params={"name": "refund"}).json()
    assert personal["body"] == "Refund order $0." and personal["skill_md"] == SKILL
    assert personal["frontmatter"]["argument-hint"] == "[order]"
    shipped = client.get("/api/skills/skill", params={"name": "house_style", "namespace": "shipped"}).json()
    assert shipped["body"] == "Be brief."
    assert shipped["skill_md"] is None
    assert client.get("/api/skills/skill", params={"name": "nope"}).status_code == 404


def test_the_editor_save_creates_a_skill_then_revises_it_keeping_the_bundled_files(client):
    created = client.put("/api/skills/personal", json={"name": "notes", "skill_md": SKILL})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["namespace"] == "personal" and body["revision_number"] == 1 and body["source"] == {"kind": "editor"}
    assert body["skill_md"] == SKILL

    # An uploaded bundle with files beside SKILL.md, then a save of SKILL.md alone: the files stay.
    files = {"SKILL.md": SKILL.encode(), "references/policy.md": b"# Policy\n"}
    assert client.post("/api/skills/import", json=files_payload("refund", files)).status_code == 201
    edited = SKILL.replace("Refund order $0.", "Refund order $0, politely.")
    saved = client.put("/api/skills/personal", json={"name": "refund", "skill_md": edited})
    assert saved.status_code == 200, saved.text
    assert saved.json()["revision_number"] == 2 and [f["path"] for f in saved.json()["files"]] == [
        "references/policy.md"
    ]
    assert client.get("/api/skills/skill", params={"name": "refund"}).json()["skill_md"] == edited
    exported = zipfile.ZipFile(io.BytesIO(client.get("/api/skills/export", params={"name": "refund"}).content))
    assert exported.read("refund/references/policy.md") == b"# Policy\n"

    # The same parser as an upload: a broken frontmatter is refused with the reason, nothing stored.
    refused = client.put("/api/skills/personal", json={"name": "broken", "skill_md": "---\ndescription: [\n---\n"})
    assert refused.status_code == 422 and "frontmatter" in refused.json()["detail"].lower()
    assert "broken" not in [s["name"] for s in client.get("/api/skills").json()["skills"]]


def test_a_personal_skill_may_share_a_shipped_name_and_the_menu_qualifies_both(client):
    created = client.post("/api/skills/import", json=files_payload("house_style", {"SKILL.md": SKILL.encode()}))
    assert created.status_code == 201
    names = {(s["namespace"], s["menu_name"]) for s in client.get("/api/skills").json()["skills"]}
    assert names == {("shipped", "shipped/house_style"), ("personal", "personal/house_style")}
    assert client.get("/api/skills/skill", params={"name": "house_style"}).json()["namespace"] == "personal"


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (files_payload("bad name", {"SKILL.md": SKILL.encode()}), "not a usable skill name"),
        (files_payload("nofile", {"README.md": b"x"}), "no SKILL.md"),
        (files_payload("unclosed", {"SKILL.md": b"---\ndescription: x\nbody"}), "never closed"),
        (files_payload("escape", {"SKILL.md": SKILL.encode(), "../x": b"y"}), "cannot be stored"),
        ({"name": "n", "files": [{"path": "SKILL.md", "content_base64": "@@@"}]}, "not valid base64"),
        ({"name": "n"}, "exactly one of"),
        ({"name": "n", "zip_base64": b64(b"not a zip")}, "not a zip"),
        ({"files": [{"path": "SKILL.md", "content_base64": b64(SKILL.encode())}]}, "`name` is required"),
    ],
)
def test_a_malformed_import_is_refused_with_the_reason_and_stores_nothing(client, payload, reason):
    response = client.post("/api/skills/import", json=payload)
    assert response.status_code == 422, response.text
    assert reason in response.json()["detail"]
    assert [s["namespace"] for s in client.get("/api/skills").json()["skills"]] == ["shipped"]


def test_delete_removes_the_skill_and_a_second_delete_is_a_404(client):
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    assert client.delete("/api/skills/personal", params={"name": "refund"}).status_code == 204
    assert client.get("/api/skills/export", params={"name": "refund"}).status_code == 404
    assert client.delete("/api/skills/personal", params={"name": "refund"}).status_code == 404
    assert (
        client.delete("/api/skills/personal", params={"name": "house_style"}).status_code == 404
    )  # shipped: not yours to delete


def test_another_user_cannot_see_export_or_delete_someone_elses_skill(app_factory):
    with app_factory("alice") as alice:
        assert (
            alice.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()})).status_code
            == 201
        )
    with app_factory("bob") as bob:
        assert [s["namespace"] for s in bob.get("/api/skills").json()["skills"]] == ["shipped"]
        assert bob.get("/api/skills/export", params={"name": "refund"}).status_code == 404
        assert bob.get("/api/skills/skill", params={"name": "refund"}).status_code == 404
        assert bob.delete("/api/skills/personal", params={"name": "refund"}).status_code == 404
    with app_factory("alice") as alice:
        assert alice.get("/api/skills/export", params={"name": "refund"}).status_code == 200


def test_an_unidentified_caller_is_refused(app_factory):
    with app_factory("") as nobody:
        assert nobody.get("/api/skills").status_code == 401
        assert (
            nobody.post("/api/skills/import", json=files_payload("x", {"SKILL.md": SKILL.encode()})).status_code == 401
        )


def test_the_public_config_announces_the_feature_without_naming_a_skill(client):
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    features = client.get("/api/config").json()["features"]["skills"]
    assert features["personal"] is True and "limits" in features
    assert "refund" not in str(features) and "house_style" not in str(features)
    assert features["picker"] == "above"


def test_the_picker_placement_is_announced_and_validated(monkeypatch):
    from rb2.skills import skills

    monkeypatch.delenv("RAGBITS_SKILLS_PICKER", raising=False)
    assert skills(picker="composer").server.config()["picker"] == "composer"
    monkeypatch.setenv("RAGBITS_SKILLS_PICKER", "off")
    assert skills().server.config()["picker"] == "off"
    assert skills(picker="above").server.config()["picker"] == "above"
    with pytest.raises(ValueError, match="skills picker must be one of"):
        skills(picker="beside")  # type: ignore[arg-type]


def test_the_public_config_carries_the_panel_words_neutral_by_default(monkeypatch):
    from rb2.skills import SkillsUi, skills

    monkeypatch.delenv("RAGBITS_SKILLS_PICKER", raising=False)
    assert skills().server.config()["ui"] == {
        "app_name": "this app",
        "core_owner": "Core team",
        "shipped_owner": "App team",
        "organization": "your organization",
        "review_noun": "review",
        "subtitles": {},
        "source_label": "Source",
        "clients": [],
        "tags": [],
    }
    ui = SkillsUi(
        app_name="Northwind",
        core_owner="dOS team",
        shipped_owner="Northwind team",
        organization="the company",
        review_noun="pull request",
        core_subtitle="Ours.",
        on_off_note="Claude has its own settings.",
    )
    assert skills(ui=ui).server.config()["ui"] == {
        "app_name": "Northwind",
        "core_owner": "dOS team",
        "shipped_owner": "Northwind team",
        "organization": "the company",
        "review_noun": "pull request",
        "subtitles": {"core": "Ours."},
        "source_label": "Source",
        "clients": [],
        "tags": [],
        "on_off_note": "Claude has its own settings.",
    }


def test_the_public_config_carries_the_declared_clients_and_the_source_label(monkeypatch):
    from rb2.skills import SkillClient, SkillsUi, skills

    monkeypatch.delenv("RAGBITS_SKILLS_PICKER", raising=False)
    ui = SkillsUi(
        source_label="GitHub",
        clients=(
            SkillClient("Chat", "Switch it on in its settings.", action="link", url="https://chat.test/settings"),
            SkillClient(
                "Agent",
                "Install it as a plugin.",
                action="command",
                command="/plugin install {name}@{marketplace}",
                marketplaces={"core": "acme-core", "contrib": "acme"},
                namespaces=("company",),
            ),
            SkillClient("Agent", "Export it.", action="export", namespaces=("personal",)),
            SkillClient("Other"),
        ),
    )
    config = skills(ui=ui).server.config()["ui"]
    assert config["source_label"] == "GitHub"
    assert config["clients"] == [
        {
            "label": "Chat",
            "text": "Switch it on in its settings.",
            "action": "link",
            "namespaces": ["company", "shipped", "personal"],
            "url": "https://chat.test/settings",
        },
        {
            "label": "Agent",
            "text": "Install it as a plugin.",
            "action": "command",
            "namespaces": ["company"],
            "command": "/plugin install {name}@{marketplace}",
            "marketplaces": {"core": "acme-core", "contrib": "acme"},
        },
        {"label": "Agent", "text": "Export it.", "action": "export", "namespaces": ["personal"]},
        {"label": "Other", "text": "", "action": "soon", "namespaces": ["company", "shipped", "personal"]},
    ]


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"label": ""}, ValueError),
        ({"label": 3}, TypeError),
        ({"label": "A", "action": "run"}, ValueError),
        ({"label": "A", "action": "link"}, ValueError),
        ({"label": "A", "action": "link", "url": "javascript:alert(1)"}, ValueError),
        ({"label": "A", "action": "command"}, ValueError),
        ({"label": "A", "marketplaces": {"core": 1}}, TypeError),
        ({"label": "A", "namespaces": ("everyone",)}, ValueError),
    ],
)
def test_a_client_row_is_refused_when_its_action_lacks_what_it_needs(kwargs, error):
    from rb2.skills import SkillClient

    with pytest.raises(error):
        SkillClient(**kwargs)


def test_the_ui_words_refuse_anything_but_strings_and_client_rows():
    from rb2.skills import SkillClient, SkillsUi

    with pytest.raises(TypeError, match="source_label"):
        SkillsUi(source_label=None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="clients"):
        SkillsUi(clients=[SkillClient("A")])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="clients"):
        SkillsUi(clients=({"label": "A"},))  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["app_name", "core_owner", "review_noun", "core_subtitle", "on_off_note"])
def test_the_panel_words_accept_strings_only(field):
    from rb2.skills import SkillsUi

    with pytest.raises(TypeError, match=field):
        SkillsUi(**{field: 3})
    with pytest.raises(TypeError, match="app_name"):
        SkillsUi(app_name=None)  # type: ignore[arg-type]
    SkillsUi(core_subtitle=None, on_off_note=None)


def test_the_panel_words_keep_their_positions():
    from rb2.skills import SkillsUi

    ui = SkillsUi("App", "Core", "Shipped", "Org", "review", "m", "c", "p", "s", "Note.")
    assert (ui.submissions_subtitle, ui.on_off_note, ui.source_label, ui.clients) == ("s", "Note.", "Source", ())


COMPANY_FILES = {"SKILL.md": b"---\ndescription: Reviews a pull request.\n---\n\nRead the diff.\n"}


class FakePublisher:
    def __init__(self) -> None:
        self.proposed: list[str] = []
        self.fail = False

    async def propose(
        self,
        name: str,
        files: Mapping[str, bytes],
        *,
        author: str,
        kind: str,
        notes: str,
        author_email: str | None = None,
    ) -> PullRequest:
        if self.fail:
            raise RuntimeError("token ghp_secret rejected")
        self.proposed.append(name)
        return PullRequest(len(self.proposed), f"https://github.test/pull/{len(self.proposed)}", "open")

    async def status(self, number: int) -> PullRequest:
        return PullRequest(number, f"https://github.test/pull/{number}", "open")


@pytest.fixture
def publisher() -> FakePublisher:
    return FakePublisher()


@pytest.fixture
def publishing_as(db_conn, tenant, tmp_path: Path, monkeypatch, publisher: FakePublisher):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    extensions = discover_extensions()
    extensions["skills"] = skills(tmp_path / "none", publisher=publisher)
    company = extensions["skills"].company_for(db_conn)
    asyncio.run(company.sync(tenant, "core", "c1", [MirroredSkill("handbook", COMPANY_FILES, "handbook")]))
    asyncio.run(company.sync(tenant, "contrib", "c1", [MirroredSkill("reviewer", COMPANY_FILES, "reviewer")]))
    asyncio.run(company.set_author(tenant, "reviewer", "alice"))

    def make(user: str) -> TestClient:
        monkeypatch.setenv("RAGBITS_USER_ID", user)
        return TestClient(
            build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
        )

    return make


@pytest.fixture
def publishing_client(publishing_as):
    with publishing_as("alice") as c:
        yield c


def test_publishing_is_off_without_a_publisher(client: TestClient) -> None:
    assert client.get("/api/config").json()["features"]["skills"]["publishing"] is False
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    assert client.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 404
    assert client.post("/api/skills/company/edit", json={"name": "refund"}).status_code == 404
    assert client.get("/api/skills").json()["skills"][-1]["submission"] is None


def test_publish_opens_a_pull_request_and_the_listing_shows_it(
    publishing_client: TestClient, publisher: FakePublisher
) -> None:
    c = publishing_client
    assert c.get("/api/config").json()["features"]["skills"]["publishing"] is True
    c.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    published = c.post("/api/skills/personal/publish", json={"name": "refund", "notes": "please"})
    assert published.status_code == 201, published.text
    assert published.json()["state"] == "open" and published.json()["url"].startswith("https://")
    assert publisher.proposed == ["refund"]
    again = c.post("/api/skills/personal/publish", json={"name": "refund"})
    assert again.status_code == 201, again.text
    assert publisher.proposed == ["refund", "refund"]
    mine = next(s for s in c.get("/api/skills").json()["skills"] if s["name"] == "refund")
    assert mine["submission"]["state"] == "open"
    assert c.post("/api/skills/personal/publish", json={"name": "ghost"}).status_code == 404


def test_a_publisher_failure_is_a_502_naming_only_the_exception_type(
    publishing_client: TestClient, publisher: FakePublisher
) -> None:
    publishing_client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    publisher.fail = True
    answer = publishing_client.post("/api/skills/personal/publish", json={"name": "refund"})
    assert answer.status_code == 502
    assert answer.json()["detail"] == "could not open the pull request: RuntimeError"
    assert "ghp_secret" not in answer.text


def test_the_company_listing_tells_core_from_contrib_mine_and_draft(publishing_client: TestClient) -> None:
    c = publishing_client
    listing = c.get("/api/skills/company").json()["skills"]
    assert [(s["name"], s["tier"], s["added"], s["mine"], s["draft"]) for s in listing] == [
        ("handbook", "core", True, False, False),
        ("reviewer", "contrib", False, True, False),
    ]
    assert c.post("/api/skills/company/edit", json={"name": "handbook"}).status_code == 403
    edited = c.post("/api/skills/company/edit", json={"name": "reviewer"})
    assert edited.status_code == 201 and edited.json()["namespace"] == "personal"
    assert c.post("/api/skills/company/edit", json={"name": "reviewer"}).status_code == 409
    assert c.post("/api/skills/company/edit", json={"name": "nope"}).status_code == 404
    assert next(s for s in c.get("/api/skills/company").json()["skills"] if s["name"] == "reviewer")["draft"] is True


def test_the_company_listing_and_a_submission_validate_against_their_models(publishing_client: TestClient) -> None:
    c = publishing_client

    def listing() -> CompanySkillsResponse:
        return CompanySkillsResponse.model_validate(c.get("/api/skills/company").json())

    first = listing()
    assert first.format == FORMAT_VERSION
    handbook, reviewer = first.skills
    assert (handbook.author.id, reviewer.author.id) == (None, "alice")
    assert all(s.commit == "c1" and s.synced_at is not None for s in first.skills)
    assert all(s.author.display_name is None and s.tags == [] and s.works_in is None for s in first.skills)
    assert handbook.counts is None
    assert reviewer.counts is not None and (reviewer.counts.installs, reviewer.counts.votes) == (0, None)
    assert (handbook.status, reviewer.status) == ("published", "published")

    assert c.post("/api/skills/company/edit", json={"name": "reviewer"}).status_code == 201
    assert listing().skills[1].status == "published"

    changed = c.put("/api/skills/personal", json={"name": "reviewer", "skill_md": SKILL})
    assert changed.status_code == 200, changed.text
    published = c.post("/api/skills/personal/publish", json={"name": "reviewer", "notes": "v2"})
    assert published.status_code == 201, published.text
    submission = SubmissionResponse.model_validate(published.json())
    assert (submission.kind, submission.state, submission.notes) == ("version", "open", "v2")
    reviewer = listing().skills[1]
    assert reviewer.submission == submission and reviewer.status == "in_review"
    listed = next(s for s in c.get("/api/skills").json()["skills"] if s["namespace"] == "personal")
    assert SubmissionResponse.model_validate(listed["submission"]) == submission


def test_the_company_listing_counts_the_people_who_added_a_contrib_skill(publishing_as) -> None:
    def installs(c: TestClient) -> int:
        listed = c.get("/api/skills/company").json()["skills"]
        return next(s for s in listed if s["name"] == "reviewer")["counts"]["installs"]

    with publishing_as("alice") as alice:
        assert alice.put("/api/skills/company/added", params={"name": "reviewer"}).status_code == 204
        assert installs(alice) == 1
    with publishing_as("bob") as bob:
        assert bob.put("/api/skills/company/added", params={"name": "reviewer"}).status_code == 204
        assert installs(bob) == 2
    with publishing_as("alice") as alice:
        assert installs(alice) == 2
    with publishing_as("bob") as bob:
        assert bob.delete("/api/skills/company/added", params={"name": "reviewer"}).status_code == 204
    with publishing_as("alice") as alice:
        assert installs(alice) == 1


def test_adding_a_contrib_skill_puts_it_in_the_listing_and_export_returns_its_zip(
    publishing_client: TestClient,
) -> None:
    c = publishing_client
    names = lambda: [(s["namespace"], s["name"]) for s in c.get("/api/skills").json()["skills"]]  # noqa: E731
    assert names() == [("company", "handbook")]
    assert c.put("/api/skills/company/added", params={"name": "reviewer"}).status_code == 204
    assert c.put("/api/skills/company/added", params={"name": "handbook"}).status_code == 404
    assert names() == [("company", "handbook"), ("company", "reviewer")]
    exported = c.get("/api/skills/export", params={"name": "company/reviewer"})
    assert exported.status_code == 200
    assert zipfile.ZipFile(io.BytesIO(exported.content)).namelist() == ["reviewer/SKILL.md"]
    assert c.delete("/api/skills/company/added", params={"name": "reviewer"}).status_code == 204
    assert c.delete("/api/skills/company/added", params={"name": "reviewer"}).status_code == 404


def test_another_user_sees_no_submission_and_cannot_work_on_or_publish_over_alices_skill(publishing_as) -> None:
    with publishing_as("alice") as alice:
        alice.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        assert alice.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201
    with publishing_as("bob") as bob:
        listed = bob.get("/api/skills").json()["skills"]
        assert "refund" not in [s["name"] for s in listed]
        assert all(s["submission"] is None for s in listed if s["namespace"] == "personal")
        assert all(s["submission"] is None for s in bob.get("/api/skills/company").json()["skills"])
        assert bob.post("/api/skills/company/edit", json={"name": "reviewer"}).status_code == 403
        assert (
            bob.post("/api/skills/import", json=files_payload("reviewer", {"SKILL.md": SKILL.encode()})).status_code
            == 409
        )
        assert bob.post("/api/skills/personal/publish", json={"name": "reviewer"}).status_code == 404
        bob.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        assert bob.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 409
        assert bob.post("/api/skills/personal/publish", json={"name": "handbook"}).status_code == 404


def test_a_failure_after_the_pull_request_opened_is_not_reported_as_a_publisher_failure(
    publishing_as, publisher: FakePublisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_row(submission: Submission) -> dict:
        raise RuntimeError("database write failed")

    monkeypatch.setattr(Submissions, "_row", staticmethod(failing_row))
    with publishing_as("alice") as alice:
        alice.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        with pytest.raises(RuntimeError, match="database write failed"):
            alice.post("/api/skills/personal/publish", json={"name": "refund"})
    assert publisher.proposed == ["refund"]


def test_a_marketplace_skill_the_caller_has_not_switched_on_still_has_a_page(publishing_client: TestClient) -> None:
    c = publishing_client
    page = c.get("/api/skills/skill", params={"namespace": "company", "name": "reviewer"})
    assert page.status_code == 200, page.text
    assert page.json()["namespace"] == "company" and page.json()["body"] == "Read the diff."
    assert c.get("/api/skills/skill", params={"namespace": "company", "name": "nope"}).status_code == 404


def test_a_company_page_has_no_skill_md_and_the_listing_what_a_page_needs(publishing_as, db_conn, tenant) -> None:
    files = {
        "SKILL.md": b'---\ndescription: Deploys.\nargument-hint: "[env]"\nmetadata:\n  team: ops\n---\n\nShip it.\n',
        "references/steps.md": b"# Steps\n",
        "scripts/run.sh": b"echo no\n",
    }
    company = skills(None).company_for(db_conn)
    url = "https://github.test/skills/tree/c2/deploy"
    asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", files, "deploy", url=url)]))
    with publishing_as("bob") as c:
        page = c.get("/api/skills/skill", params={"namespace": "company", "name": "deploy"}).json()
        assert page["skill_md"] is None and page["body"] == "Ship it."
        listing = c.get("/api/skills/company").json()["skills"]
    listed = next(s for s in listing if s["name"] == "deploy")
    assert (listed["mode"], listed["argument_hint"], listed["metadata"]) == ("both", "[env]", {"team": "ops"})
    assert [f["path"] for f in listed["files"]] == ["references/steps.md", "scripts/run.sh"]
    assert [(u["kind"], u["executes"]) for u in listed["unavailable"]] == [("scripts", True)]
    assert listed["source_url"] == url
    assert next(s for s in listing if s["name"] == "handbook")["source_url"] is None


def test_the_company_listing_says_when_a_skill_last_changed_in_the_repo(publishing_as, db_conn, tenant) -> None:
    company = skills(None).company_for(db_conn)
    changed_at = datetime(2026, 12, 14, 9, tzinfo=timezone.utc)
    asyncio.run(
        company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", COMPANY_FILES, "deploy", updated_at=changed_at)])
    )
    with publishing_as("bob") as c:
        listing = CompanySkillsResponse.model_validate(c.get("/api/skills/company").json()).skills
    by_name = {s.name: s for s in listing}
    assert by_name["deploy"].updated_at == changed_at and by_name["deploy"].synced_at is not None
    assert by_name["handbook"].updated_at is None


def test_the_file_route_sends_one_listed_text_file_of_any_skill_the_caller_can_open(publishing_as, db_conn, tenant):
    files = {"SKILL.md": COMPANY_FILES["SKILL.md"], "references/steps.md": b"# Steps\n", "logo.png": b"\x89PNG\r\n"}
    company = skills(None).company_for(db_conn)
    asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", files, "deploy")]))
    with publishing_as("alice") as alice:
        personal = {"SKILL.md": SKILL.encode(), "notes.txt": b"plain"}
        assert alice.post("/api/skills/import", json=files_payload("refund", personal)).status_code == 201

        def get(namespace: str, name: str, path: str):
            return alice.get("/api/skills/file", params={"namespace": namespace, "name": name, "path": path})

        steps = get("company", "deploy", "references/steps.md")
        assert steps.status_code == 200, steps.text
        assert steps.json() == {
            "path": "references/steps.md",
            "content_type": "text/markdown",
            "size": 8,
            "text": "# Steps\n",
        }
        assert get("personal", "refund", "notes.txt").json()["text"] == "plain"
        assert get("company", "deploy", "logo.png").status_code == 415
        assert get("company", "deploy", "../reviewer/SKILL.md").status_code == 404
        assert get("company", "deploy", "references/../SKILL.md").status_code == 404
        assert get("company", "deploy", "missing.md").status_code == 404
        assert get("company", "nope", "references/steps.md").status_code == 404
    with publishing_as("bob") as bob:
        params = {"namespace": "personal", "name": "refund", "path": "notes.txt"}
        assert bob.get("/api/skills/file", params=params).status_code == 404


def test_the_file_route_reads_a_shipped_skills_files(client) -> None:
    params = {"namespace": "shipped", "name": "house_style", "path": "examples.md"}
    answer = client.get("/api/skills/file", params=params)
    assert answer.status_code == 200, answer.text
    assert answer.json()["text"] == "- short\n"


def test_the_public_config_carries_the_tag_list_and_refuses_a_bad_one(monkeypatch):
    from rb2.skills import SkillsUi

    monkeypatch.delenv("RAGBITS_SKILLS_PICKER", raising=False)
    assert skills(ui=SkillsUi(tags=("Dev", "Data"))).server.config()["ui"]["tags"] == ["Dev", "Data"]
    with pytest.raises(TypeError, match="tags"):
        SkillsUi(tags=["Dev"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="tags"):
        SkillsUi(tags=("Dev", 3))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="tags"):
        SkillsUi(tags=(" ",))
    with pytest.raises(ValueError, match="commas"):
        SkillsUi(tags=("Dev, Data",))


def skill_md_with(metadata: str) -> str:
    return f"---\ndescription: When money is owed.\nmetadata:\n{metadata}---\n\nRefund order $0.\n"


@pytest.fixture
def tagged_client(db_conn, tenant, tmp_path: Path, monkeypatch):
    from rb2.skills import SkillsUi

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["skills"] = skills(tmp_path / "none", ui=SkillsUi(tags=("Dev", "Data", "Docs", "HR")))
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
    with TestClient(app) as c:
        yield c


def test_a_save_carries_where_it_works_and_its_tags_into_the_listing(tagged_client: TestClient) -> None:
    text = skill_md_with('  works_in: outside_app\n  tags: "Dev, Data"\n  team: ops\n')
    saved = tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": text})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["works_in"], saved.json()["tags"]) == ("outside_app", ["Dev", "Data"])
    assert saved.json()["metadata"] == {"works_in": "outside_app", "tags": "Dev, Data", "team": "ops"}
    listed = next(s for s in tagged_client.get("/api/skills").json()["skills"] if s["name"] == "refund")
    assert (listed["works_in"], listed["tags"]) == ("outside_app", ["Dev", "Data"])
    page = tagged_client.get("/api/skills/skill", params={"name": "refund", "namespace": "personal"}).json()
    assert page["skill_md"] == text


def test_a_skill_without_the_fields_lists_none(client: TestClient) -> None:
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    listed = next(s for s in client.get("/api/skills").json()["skills"] if s["name"] == "refund")
    assert (listed["works_in"], listed["tags"]) == (None, [])


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ("  works_in: sometimes\n", "metadata.works_in` must be one of everywhere, app_only, outside_app"),
        ('  tags: "Dev, Data, Docs, HR"\n', "at most 3 tags"),
        ("  tags: Sales\n", "'Sales' is not one of the tags here: Dev, Data, Docs, HR"),
        ("  tags: [Dev, Data]\n", "one comma-separated string"),
    ],
)
def test_a_save_refuses_fields_the_panel_cannot_show_with_the_reason(
    tagged_client: TestClient, metadata: str, reason: str
) -> None:
    response = tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": skill_md_with(metadata)})
    assert response.status_code == 422
    assert reason in response.json()["detail"]
    assert tagged_client.get("/api/skills/skill", params={"name": "refund"}).status_code == 404


def test_without_a_tag_list_any_tag_is_saved_but_still_at_most_three(client: TestClient) -> None:
    ok = client.put("/api/skills/personal", json={"name": "refund", "skill_md": skill_md_with("  tags: Anything\n")})
    assert ok.status_code == 200, ok.text
    assert ok.json()["tags"] == ["Anything"]
    four = skill_md_with("  tags: a, b, c, d\n")
    assert client.put("/api/skills/personal", json={"name": "refund", "skill_md": four}).status_code == 422


def test_the_company_listing_carries_where_a_skill_works_and_its_tags(publishing_as, db_conn, tenant) -> None:
    files = {"SKILL.md": b"---\ndescription: Deploys.\nmetadata:\n  works_in: app_only\n  tags: Dev\n---\n\nShip.\n"}
    company = skills(None).company_for(db_conn)
    asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", files, "deploy")]))
    with publishing_as("bob") as c:
        listing = CompanySkillsResponse.model_validate(c.get("/api/skills/company").json())
    deploy = next(s for s in listing.skills if s.name == "deploy")
    assert (deploy.works_in, deploy.tags) == ("app_only", ["Dev"])


def test_save_and_import_refuse_a_core_name_and_someone_elses_marketplace_name(publishing_as) -> None:
    with publishing_as("bob") as bob:
        for name, reason in (("handbook", "a core skill"), ("reviewer", "someone else's skill in the marketplace")):
            saved = bob.put("/api/skills/personal", json={"name": name, "skill_md": SKILL})
            assert saved.status_code == 409 and reason in saved.json()["detail"]
            by_files = bob.post("/api/skills/import", json=files_payload(name, {"SKILL.md": SKILL.encode()}))
            assert by_files.status_code == 409 and reason in by_files.json()["detail"]
            by_zip = bob.post("/api/skills/import", json={"zip_base64": zipped(name, {"SKILL.md": SKILL.encode()})})
            assert by_zip.status_code == 409 and reason in by_zip.json()["detail"]
        assert all(s["namespace"] != "personal" for s in bob.get("/api/skills").json()["skills"])


def test_the_author_may_save_and_import_their_own_marketplace_name(publishing_as) -> None:
    with publishing_as("alice") as alice:
        assert alice.put("/api/skills/personal", json={"name": "reviewer", "skill_md": SKILL}).status_code == 200
        imported = alice.post("/api/skills/import", json=files_payload("reviewer", {"SKILL.md": SKILL.encode()}))
        assert imported.status_code == 201, imported.text
        assert alice.put("/api/skills/personal", json={"name": "handbook", "skill_md": SKILL}).status_code == 409


def test_publishing_a_name_the_company_repos_refuse_is_a_422_with_the_reason(publishing_client: TestClient) -> None:
    c = publishing_client
    assert c.put("/api/skills/personal", json={"name": "pr_review", "skill_md": SKILL}).status_code == 200
    refused = c.post("/api/skills/personal/publish", json={"name": "pr_review"})
    assert refused.status_code == 422
    assert "no `_` in a name" in refused.json()["detail"]


def test_save_and_import_keep_the_link_to_the_company_version_the_copy_was_made_from(publishing_client) -> None:
    c = publishing_client
    assert c.post("/api/skills/company/edit", json={"name": "reviewer"}).status_code == 201

    def source() -> dict:
        listed = c.get("/api/skills").json()["skills"]
        return next(s for s in listed if s["namespace"] == "personal" and s["name"] == "reviewer")["source"]

    assert source() == {"kind": "edit", "company_version": 1}
    assert c.put("/api/skills/personal", json={"name": "reviewer", "skill_md": SKILL}).status_code == 200
    assert source() == {"kind": "editor", "company_version": 1}
    imported = c.post("/api/skills/import", json=files_payload("reviewer", {"SKILL.md": SKILL.encode()}))
    assert imported.status_code == 201
    assert source() == {"kind": "upload", "company_version": 1}


def personal_entry(c: TestClient, name: str) -> dict:
    return next(s for s in c.get("/api/skills").json()["skills"] if s["namespace"] == "personal" and s["name"] == name)


def test_a_copy_lists_whether_it_matches_its_marketplace_version(publishing_client, db_conn, tenant) -> None:
    c = publishing_client
    company = skills(None).company_for(db_conn)

    def release(commit: str, text: bytes) -> None:
        asyncio.run(company.sync(tenant, "contrib", commit, [MirroredSkill("reviewer", {"SKILL.md": text}, "r")]))

    c.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL})
    assert (personal_entry(c, "refund")["sync"], personal_entry(c, "refund")["base_version"]) == (None, None)

    c.post("/api/skills/company/edit", json={"name": "reviewer"})
    assert (personal_entry(c, "reviewer")["sync"], personal_entry(c, "reviewer")["base_version"]) == ("in_sync", 1)

    c.put("/api/skills/personal", json={"name": "reviewer", "skill_md": SKILL})
    assert personal_entry(c, "reviewer")["sync"] == "personal_ahead"

    release("c2", b"---\ndescription: Reviews a pull request.\n---\n\nRead the diff twice.\n")
    assert (personal_entry(c, "reviewer")["sync"], personal_entry(c, "reviewer")["base_version"]) == ("both_changed", 1)

    c.delete("/api/skills/personal", params={"name": "reviewer"})
    c.post("/api/skills/company/edit", json={"name": "reviewer"})
    release("c3", b"---\ndescription: Reviews a pull request.\n---\n\nRead the diff three times.\n")
    assert (personal_entry(c, "reviewer")["sync"], personal_entry(c, "reviewer")["base_version"]) == (
        "marketplace_newer",
        2,
    )


def test_only_the_authors_own_copy_has_a_sync_state(publishing_as, db_conn, tenant) -> None:
    company = skills(None).company_for(db_conn)
    with publishing_as("alice") as alice:
        alice.put("/api/skills/personal", json={"name": "deploy", "skill_md": SKILL})
    files = {"SKILL.md": SKILL.encode()}
    asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", files, "deploy")]))
    asyncio.run(company.set_author(tenant, "deploy", "bob"))
    with publishing_as("alice") as alice:
        assert personal_entry(alice, "deploy")["sync"] is None


def test_a_copy_whose_stored_file_cannot_be_read_still_lists_without_a_sync_state(
    publishing_client, monkeypatch
) -> None:
    c = publishing_client
    c.post("/api/skills/company/edit", json={"name": "reviewer"})

    async def broken(self, record):
        raise OSError("disk gone")

    monkeypatch.setattr(SkillStore, "aexport", broken)
    listed = c.get("/api/skills")

    assert listed.status_code == 200
    assert personal_entry(c, "reviewer")["sync"] is None


def test_pull_replaces_the_copy_with_the_marketplace_version(publishing_client, db_conn, tenant) -> None:
    c = publishing_client
    newer = b"---\ndescription: Reviews a pull request.\n---\n\nRead the diff twice.\n"
    c.post("/api/skills/company/edit", json={"name": "reviewer"})
    c.put("/api/skills/personal", json={"name": "reviewer", "skill_md": SKILL})
    company = skills(None).company_for(db_conn)
    asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("reviewer", {"SKILL.md": newer}, "r")]))

    pulled = c.post("/api/skills/company/edit", json={"name": "reviewer", "replace": True})

    assert pulled.status_code == 201, pulled.text
    entry = personal_entry(c, "reviewer")
    assert (entry["sync"], entry["base_version"], entry["revision_number"]) == ("in_sync", 2, 3)
    assert entry["source"] == {"kind": "edit", "company_version": 2}
    assert c.get("/api/skills/skill", params={"name": "reviewer"}).json()["skill_md"] == newer.decode()


def test_pull_and_edit_need_no_publisher_but_only_the_author_may_use_them(db_conn, tenant, tmp_path, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    extensions = discover_extensions()
    extensions["skills"] = skills(tmp_path / "none")
    company = extensions["skills"].company_for(db_conn)
    asyncio.run(company.sync(tenant, "contrib", "c1", [MirroredSkill("reviewer", COMPANY_FILES, "reviewer")]))
    asyncio.run(company.set_author(tenant, "reviewer", "alice"))

    def as_user(user: str) -> TestClient:
        monkeypatch.setenv("RAGBITS_USER_ID", user)
        return TestClient(
            build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
        )

    with as_user("alice") as alice:
        assert alice.post("/api/skills/company/edit", json={"name": "reviewer", "replace": True}).status_code == 201
        assert alice.post("/api/skills/company/edit", json={"name": "reviewer", "replace": True}).status_code == 201
        assert personal_entry(alice, "reviewer")["sync"] == "in_sync"
    with as_user("bob") as bob:
        assert bob.post("/api/skills/company/edit", json={"name": "reviewer", "replace": True}).status_code == 403


def test_delete_is_a_409_while_the_skills_pull_request_is_in_review(publishing_client) -> None:
    c = publishing_client
    c.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL})
    assert c.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201

    refused = c.delete("/api/skills/personal", params={"name": "refund"})

    assert refused.status_code == 409
    assert "after the review ends" in refused.json()["detail"]
    assert personal_entry(c, "refund")["name"] == "refund"


def test_fork_copies_a_company_skill_under_a_new_name_linked_to_its_version(publishing_as, db_conn, tenant) -> None:
    files = {"SKILL.md": b"---\nname: deploy\ndescription: Deploys.\n---\n\nShip.\n", "notes.md": b"- tag first\n"}
    company = skills(None).company_for(db_conn)
    asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", files, "deploy")]))
    with publishing_as("bob") as bob:
        forked = bob.post("/api/skills/company/fork", json={"name": "deploy", "new_name": "deploy-copy"})

        assert forked.status_code == 201, forked.text
        assert forked.json()["source"] == {
            "kind": "fork",
            "from": "deploy",
            "from_namespace": "company",
            "company_version": 1,
        }
        page = bob.get("/api/skills/skill", params={"name": "deploy-copy"}).json()
        assert page["skill_md"] == "---\nname: deploy-copy\ndescription: Deploys.\n---\n\nShip.\n"
        assert [f["path"] for f in page["files"]] == ["notes.md"]
        assert personal_entry(bob, "deploy-copy")["sync"] is None

        bob.put("/api/skills/personal", json={"name": "deploy-copy", "skill_md": SKILL})
        assert personal_entry(bob, "deploy-copy")["source"]["from"] == "deploy"


def test_fork_applies_the_name_rules_of_a_new_skill(publishing_as) -> None:
    malformed = [(name, 422) for name in ("[", "@x", "a: b: c")]
    with publishing_as("bob") as bob:
        bob.put("/api/skills/personal", json={"name": "mine", "skill_md": SKILL})
        for new_name, status in (("handbook", 409), ("reviewer", 409), ("mine", 409), ("Bad Name", 422), *malformed):
            forked = bob.post("/api/skills/company/fork", json={"name": "reviewer", "new_name": new_name})
            assert forked.status_code == status, (new_name, forked.text)
        assert bob.post("/api/skills/company/fork", json={"name": "nope", "new_name": "x"}).status_code == 404
        assert bob.post("/api/skills/company/fork", json={"name": "handbook", "new_name": "hb"}).status_code == 201


def test_the_company_listing_hides_other_peoples_user_ids(publishing_as) -> None:
    def author() -> str | None:
        skills_listed = person.get("/api/skills/company").json()["skills"]
        return next(s for s in skills_listed if s["name"] == "reviewer")["author"]["id"]

    with publishing_as("alice") as person:
        assert author() == "alice"
    with publishing_as("bob") as person:
        assert author() is None


def test_creating_a_skill_under_a_name_in_use_is_refused(publishing_as) -> None:
    with publishing_as("bob") as bob:
        new = {"name": "mine", "skill_md": SKILL, "create": True}
        assert bob.put("/api/skills/personal", json=new).status_code == 200
        again = bob.put("/api/skills/personal", json={**new, "skill_md": SKILL + "More.\n"})
        assert again.status_code == 409 and "pick another name" in again.json()["detail"]
        assert personal_entry(bob, "mine")["revision_number"] == 1


def test_fork_refuses_every_name_in_the_company_mirror_even_the_authors_own(publishing_as) -> None:
    with publishing_as("alice") as alice:
        for source, new_name in (("handbook", "reviewer"), ("handbook", "handbook"), ("reviewer", "reviewer")):
            forked = alice.post("/api/skills/company/fork", json={"name": source, "new_name": new_name})
            assert forked.status_code == 409, (source, new_name, forked.text)
            assert "pick another name" in forked.json()["detail"]
        assert [s for s in alice.get("/api/skills").json()["skills"] if s["namespace"] == "personal"] == []


def test_fork_of_a_shipped_skill_the_callers_scopes_do_not_allow_is_a_404(
    db_conn, tenant, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    shipped = tmp_path / "shipped"
    (shipped / "secret").mkdir(parents=True)
    (shipped / "secret" / "SKILL.md").write_text(
        "---\ndescription: Gated.\nmetadata:\n  restricted: true\n---\n\nQuietly.\n"
    )
    extensions = {**discover_extensions(), "skills": skills(shipped)}
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
    with TestClient(app) as bob:
        forked = bob.post(
            "/api/skills/company/fork", json={"name": "secret", "new_name": "mine", "namespace": "shipped"}
        )
        assert forked.status_code == 404, forked.text
        assert [s for s in bob.get("/api/skills").json()["skills"] if s["namespace"] == "personal"] == []


def test_delete_is_a_409_while_changes_are_requested_too(publishing_client, db_conn, tenant) -> None:
    c = publishing_client
    c.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL})
    assert c.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201

    def request_changes(txn) -> None:
        key = (tenant, "alice", "refund")
        txn.put(SUBMISSIONS, key, {**txn.get(SUBMISSIONS, key), "state": "changes_requested"})

    asyncio.run(db_conn.awrite(request_changes, SUBMISSIONS.module_id))

    refused = c.delete("/api/skills/personal", params={"name": "refund"})

    assert refused.status_code == 409
    assert "after the review ends" in refused.json()["detail"]
    assert personal_entry(c, "refund")["name"] == "refund"


def test_pull_and_fork_refuse_another_users_or_another_tenants_skill(publishing_as, db_conn, tenant2) -> None:
    company = skills(None).company_for(db_conn)
    asyncio.run(company.sync(tenant2, "contrib", "c1", [MirroredSkill("elsewhere", COMPANY_FILES, "elsewhere")]))
    asyncio.run(company.set_author(tenant2, "elsewhere", "bob"))
    with publishing_as("alice") as alice:
        alice.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL})
    with publishing_as("bob") as bob:
        pull = bob.post("/api/skills/company/edit", json={"name": "reviewer", "replace": True})
        assert pull.status_code == 403, pull.text
        for name in ("refund", "elsewhere"):
            assert bob.post("/api/skills/company/edit", json={"name": name}).status_code == 404, name
            forked = bob.post("/api/skills/company/fork", json={"name": name, "new_name": "mine"})
            assert forked.status_code == 404, (name, forked.text)
        assert [s for s in bob.get("/api/skills").json()["skills"] if s["namespace"] == "personal"] == []


def test_fork_copies_a_shipped_skill_with_its_files(client) -> None:
    forked = client.post(
        "/api/skills/company/fork", json={"name": "house_style", "new_name": "my-style", "namespace": "shipped"}
    )

    assert forked.status_code == 201, forked.text
    assert forked.json()["source"] == {"kind": "fork", "from": "house_style", "from_namespace": "shipped"}
    assert [f["path"] for f in forked.json()["files"]] == ["examples.md"]
    missing = {"name": "nope", "new_name": "x", "namespace": "shipped"}
    assert client.post("/api/skills/company/fork", json=missing).status_code == 404


def test_saving_an_existing_skill_skips_the_name_rule_when_a_marketplace_skill_took_its_name_later(
    publishing_as, db_conn, tenant
) -> None:
    with publishing_as("bob") as bob:
        assert bob.put("/api/skills/personal", json={"name": "mine", "skill_md": SKILL}).status_code == 200
        company = skills(None).company_for(db_conn)
        asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("mine", COMPANY_FILES, "mine")]))
        asyncio.run(company.set_author(tenant, "mine", "alice"))
        edited = SKILL + "\nMore.\n"
        saved = bob.put("/api/skills/personal", json={"name": "mine", "skill_md": edited})
        assert saved.status_code == 200, saved.text
        assert saved.json()["skill_md"] == edited


def test_saving_your_own_copy_works_while_the_marketplace_row_has_no_author(publishing_as, db_conn, tenant) -> None:
    with publishing_as("bob") as bob:
        assert bob.put("/api/skills/personal", json={"name": "mine", "skill_md": SKILL}).status_code == 200
        company = skills(None).company_for(db_conn)
        asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("mine", COMPANY_FILES, "mine")]))
        assert (
            bob.put("/api/skills/personal", json={"name": "mine", "skill_md": SKILL + "\nMore.\n"}).status_code == 200
        )


@pytest.mark.parametrize("metadata", ['  tags: "Dev, Data, Docs, HR"\n', "  tags: Sales\n", "  tags: [Dev, Data]\n"])
def test_a_skill_imported_with_bad_tags_saves_when_only_its_text_changes(
    tagged_client: TestClient, metadata: str
) -> None:
    text = skill_md_with(metadata)
    imported = tagged_client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": text.encode()}))
    assert imported.status_code == 201, imported.text
    edited = text.replace("$0.", "$0, now.")
    saved = tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": edited})
    assert saved.status_code == 200, saved.text
    changed = edited.replace(metadata, "  tags: Nope\n")
    assert tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": changed}).status_code == 422


def test_a_skill_imported_with_a_bad_works_in_saves_unchanged_but_not_changed_to_another_bad_one(
    tagged_client: TestClient,
) -> None:
    text = skill_md_with("  works_in: sometimes\n")
    tagged_client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": text.encode()}))
    same = text.replace("$0.", "$0, now.")
    assert tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": same}).status_code == 200
    other = same.replace("sometimes", "never")
    assert tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": other}).status_code == 422


def test_the_publish_check_says_what_publish_would_do_without_opening_anything(
    publishing_as, publisher: FakePublisher, db_conn, tenant
) -> None:
    def check(c: TestClient, name: str) -> dict:
        answer = c.get("/api/skills/personal/publish/check", params={"name": name})
        assert answer.status_code == 200, answer.text
        PublishCheckResponse.model_validate(answer.json())
        return answer.json()

    with publishing_as("alice") as alice:
        alice.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        assert check(alice, "refund") == {
            "kind": "publish",
            "refusal": None,
            "reason": None,
            "rule": None,
            "max_description_chars": 1024,
        }
        assert check(alice, "ghost")["refusal"] == "not_found"

        scripted = {"SKILL.md": SKILL.encode(), "scripts/run.sh": b"echo hi\n"}
        alice.post("/api/skills/import", json=files_payload("runner", scripted))
        assert check(alice, "runner")["refusal"] == "runs_code"

        assert alice.post("/api/skills/company/edit", json={"name": "reviewer"}).status_code == 201
        unchanged = check(alice, "reviewer")
        assert (unchanged["kind"], unchanged["refusal"]) == (None, "nothing_to_submit")
        assert "nothing changed" in unchanged["reason"]

        alice.post("/api/skills/import", json=files_payload("deploy", {"SKILL.md": SKILL.encode()}))
        company = skills(None).company_for(db_conn)
        asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("deploy", COMPANY_FILES, "deploy")]))
        assert check(alice, "deploy")["refusal"] == "name_taken"

        assert alice.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201
        again = check(alice, "refund")
        assert (again["kind"], again["refusal"]) == ("publish", None)
    with publishing_as("bob") as bob:
        bob.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        assert check(bob, "refund")["refusal"] == "name_taken"
    assert publisher.proposed == ["refund"]


def test_the_publish_check_says_publishing_is_off_instead_of_404(client: TestClient) -> None:
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    answer = client.get("/api/skills/personal/publish/check", params={"name": "refund"})
    assert answer.status_code == 200
    assert answer.json() == {
        "kind": None,
        "refusal": "publishing_off",
        "reason": "publishing is off",
        "rule": None,
        "max_description_chars": 1024,
    }


def test_a_submission_says_when_it_was_opened(publishing_client: TestClient) -> None:
    c = publishing_client
    c.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    published = c.post("/api/skills/personal/publish", json={"name": "refund"}).json()
    assert datetime.fromisoformat(published["updated_at"].replace("Z", "+00:00")).tzinfo is not None
    listed = next(s for s in c.get("/api/skills").json()["skills"] if s["name"] == "refund")
    assert listed["submission"]["updated_at"] == published["updated_at"]


class ScopesByUser:
    """A scope source that grants ``skills:booking_change`` to carol alone."""

    async def scopes_for(self, principal, db) -> frozenset[str]:
        return frozenset({"skills:booking_change"}) if principal.user_id == "carol" else frozenset()


def test_a_restricted_shipped_skill_has_no_page_and_no_files_without_its_scope(
    db_conn, tenant, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    gated = tmp_path / "shipped" / "booking_change"
    gated.mkdir(parents=True)
    (gated / "SKILL.md").write_text(
        "---\ndescription: Moving a booked trip.\nmetadata:\n  restricted: true\n---\n\nConfirm the fare rules.\n"
    )
    (gated / "rules.md").write_text("- fares\n")
    # One extension may decide scopes: this one stands in for the installed permissions extension.
    installed = {name: ext for name, ext in discover_extensions().items() if name != "permissions"}
    extensions = {
        **installed,
        "skills": skills(tmp_path / "shipped"),
        "scopes": Extension(id="scopes", policy=Policy(scope_source=ScopesByUser)),
    }
    skill = {"namespace": "shipped", "name": "booking_change"}
    file = {**skill, "path": "rules.md"}

    def as_user(user: str) -> TestClient:
        monkeypatch.setenv("RAGBITS_USER_ID", user)
        return TestClient(
            build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
        )

    with as_user("alice") as alice:
        assert alice.get("/api/skills/skill", params=skill).status_code == 404
        assert alice.get("/api/skills/file", params=file).status_code == 404
    with as_user("carol") as carol:
        assert carol.get("/api/skills/skill", params=skill).status_code == 200
        assert carol.get("/api/skills/file", params=file).json()["text"] == "- fares\n"


def test_a_company_skill_of_another_tenant_has_no_page_and_no_files(publishing_client, db_conn, tenant2) -> None:
    files = {"SKILL.md": COMPANY_FILES["SKILL.md"], "references/steps.md": b"# Steps\n"}
    company = skills(None).company_for(db_conn)
    asyncio.run(company.sync(tenant2, "contrib", "c1", [MirroredSkill("deploy", files, "deploy")]))
    skill = {"namespace": "company", "name": "deploy"}
    assert publishing_client.get("/api/skills/skill", params=skill).status_code == 404
    assert publishing_client.get("/api/skills/file", params={**skill, "path": "references/steps.md"}).status_code == 404
    assert "deploy" not in [s["name"] for s in publishing_client.get("/api/skills/company").json()["skills"]]


NAMED = "---\nname: refund\ndescription: When the user asks for money back.\n---\n\nRefund order $0.\n"


def set_submission_state(db_conn, tenant: str, user: str, name: str, state: str) -> None:
    from rb2.db import Context
    from rb2.skills.store import SUBMISSIONS

    def write(txn) -> None:
        txn.put(SUBMISSIONS, (tenant, user, name), {**txn.get(SUBMISSIONS, (tenant, user, name)), "state": state})

    asyncio.run(db_conn.awrite(write, SUBMISSIONS.module_id, replicate=Context(tenant)))


def submission_names(db_conn, tenant: str, user: str) -> list[str]:
    from rb2.skills.store import SUBMISSIONS

    return asyncio.run(db_conn.aread(lambda view: [key[2] for key, _ in view.prefix(SUBMISSIONS, tenant, user)]))


def test_a_rename_moves_the_skill_its_files_and_its_name_line(client: TestClient) -> None:
    files = {"SKILL.md": NAMED.encode(), "references/policy.md": b"# Policy\n", "logo.png": b"\x89PNG\r\n"}
    assert client.post("/api/skills/import", json=files_payload("refund", files)).status_code == 201

    renamed = client.post("/api/skills/personal/rename", json={"name": "refund", "new_name": "money-back"})

    assert renamed.status_code == 200, renamed.text
    body = renamed.json()
    assert (body["name"], body["revision_number"]) == ("money-back", 2)
    assert body["skill_md"] == NAMED.replace("name: refund", "name: money-back")
    assert body["source"] == {"kind": "rename", "renamed_from": "refund"}
    assert [f["path"] for f in body["files"]] == ["logo.png", "references/policy.md"]
    personal = [s["name"] for s in client.get("/api/skills").json()["skills"] if s["namespace"] == "personal"]
    assert personal == ["money-back"]
    assert client.get("/api/skills/skill", params={"name": "refund"}).status_code == 404
    page = client.get("/api/skills/file", params={"name": "money-back", "path": "references/policy.md"})
    assert page.status_code == 200 and page.json()["text"] == "# Policy\n"
    exported = client.get("/api/skills/export", params={"name": "money-back"})
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == {
            "money-back/SKILL.md": NAMED.replace("name: refund", "name: money-back").encode(),
            "money-back/logo.png": b"\x89PNG\r\n",
            "money-back/references/policy.md": b"# Policy\n",
        }


def test_a_skill_whose_name_someone_elses_marketplace_skill_took_can_be_renamed(publishing_as, db_conn, tenant):
    with publishing_as("bob") as bob:
        assert bob.put("/api/skills/personal", json={"name": "mine", "skill_md": SKILL}).status_code == 200
        company = skills(None).company_for(db_conn)
        asyncio.run(company.sync(tenant, "contrib", "c2", [MirroredSkill("mine", COMPANY_FILES, "mine")]))
        asyncio.run(company.set_author(tenant, "mine", "alice"))
        renamed = bob.post("/api/skills/personal/rename", json={"name": "mine", "new_name": "mine-too"})
        assert renamed.status_code == 200, renamed.text


def test_a_copy_of_your_own_marketplace_skill_keeps_its_name(publishing_client: TestClient) -> None:
    c = publishing_client
    assert c.post("/api/skills/company/edit", json={"name": "reviewer"}).status_code == 201
    refused = c.post("/api/skills/personal/rename", json={"name": "reviewer", "new_name": "reviewer-two"})
    assert refused.status_code == 409
    assert "copy of your marketplace skill" in refused.json()["detail"]
    assert [s["name"] for s in c.get("/api/skills").json()["skills"] if s["namespace"] == "personal"] == ["reviewer"]


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("open", "in review"),
        ("changes_requested", "in review"),
        ("checks_failed", "in review"),
        ("merged", "merged and reaches the marketplace soon"),
    ],
)
def test_a_skill_with_a_submission_in_review_or_merged_keeps_its_name(
    publishing_client: TestClient, db_conn, tenant, state: str, reason: str
) -> None:
    c = publishing_client
    c.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    assert c.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201
    set_submission_state(db_conn, tenant, "alice", "refund", state)
    refused = c.post("/api/skills/personal/rename", json={"name": "refund", "new_name": "money-back"})
    assert refused.status_code == 409 and reason in refused.json()["detail"]
    saved = c.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL, "new_name": "money-back"})
    assert saved.status_code == 409
    assert c.get("/api/skills/skill", params={"name": "refund"}).status_code == 200


def test_a_rename_drops_a_closed_submission_of_the_old_name(publishing_client: TestClient, db_conn, tenant) -> None:
    c = publishing_client
    c.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    assert c.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201
    set_submission_state(db_conn, tenant, "alice", "refund", "closed")
    renamed = c.post("/api/skills/personal/rename", json={"name": "refund", "new_name": "money-back"})
    assert renamed.status_code == 200, renamed.text
    assert submission_names(db_conn, tenant, "alice") == []
    listed = next(s for s in c.get("/api/skills").json()["skills"] if s["name"] == "money-back")
    assert listed["submission"] is None


@pytest.mark.parametrize(
    ("new_name", "status", "reason"),
    [
        ("Money Back", 422, "not a usable skill name"),
        ("refund", 422, "the name the skill has"),
        ("handbook", 409, "a core skill"),
        ("reviewer", 409, "your own skill in the marketplace"),
        ("notes", 409, "you already have a skill called 'notes'"),
    ],
)
def test_a_new_name_follows_the_rules_of_a_new_skill(
    publishing_client: TestClient, new_name: str, status: int, reason: str
) -> None:
    c = publishing_client
    c.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    c.post("/api/skills/import", json=files_payload("notes", {"SKILL.md": SKILL.encode()}))
    refused = c.post("/api/skills/personal/rename", json={"name": "refund", "new_name": new_name})
    assert refused.status_code == status, refused.text
    assert reason in refused.json()["detail"]
    assert c.get("/api/skills/skill", params={"name": "refund"}).status_code == 200


def test_a_new_name_may_not_be_someone_elses_marketplace_skill(publishing_as) -> None:
    with publishing_as("bob") as bob:
        bob.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        refused = bob.post("/api/skills/personal/rename", json={"name": "refund", "new_name": "reviewer"})
        assert refused.status_code == 409 and "someone else's skill" in refused.json()["detail"]


def test_a_rename_of_a_skill_the_caller_does_not_have_is_a_404(app_factory) -> None:
    with app_factory("alice") as alice:
        alice.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    with app_factory("bob") as bob:
        assert bob.post("/api/skills/personal/rename", json={"name": "refund", "new_name": "x"}).status_code == 404
        saved = bob.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL, "new_name": "x"})
        assert saved.status_code == 404


def test_a_save_with_a_new_name_renames_and_saves_in_one_revision(client: TestClient) -> None:
    files = {"SKILL.md": NAMED.encode(), "examples.md": b"- one\n"}
    client.post("/api/skills/import", json=files_payload("refund", files))
    edited = NAMED.replace("$0.", "$0, politely.")
    saved = client.put(
        "/api/skills/personal",
        json={"name": "refund", "new_name": "money-back", "skill_md": edited, "files": {"examples.md": "- two\n"}},
    )
    assert saved.status_code == 200, saved.text
    assert (saved.json()["name"], saved.json()["revision_number"]) == ("money-back", 2)
    assert saved.json()["skill_md"] == edited.replace("name: refund", "name: money-back")
    assert saved.json()["source"] == {"kind": "editor", "renamed_from": "refund"}
    text = client.get("/api/skills/file", params={"name": "money-back", "path": "examples.md"}).json()["text"]
    assert text == "- two\n"


def test_a_save_adds_edits_and_deletes_text_files_in_one_revision_and_keeps_binary_ones(client: TestClient) -> None:
    files = {"SKILL.md": SKILL.encode(), "examples.md": b"- one\n", "old.md": b"old\n", "logo.png": b"\x89PNG\r\n"}
    client.post("/api/skills/import", json=files_payload("refund", files))
    saved = client.put(
        "/api/skills/personal",
        json={
            "name": "refund",
            "skill_md": SKILL,
            "files": {"examples.md": "- two\n", "old.md": None, "references/new.md": "# New\n"},
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["revision_number"] == 2
    assert [f["path"] for f in saved.json()["files"]] == ["examples.md", "logo.png", "references/new.md"]
    exported = client.get("/api/skills/export", params={"name": "refund"})
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == {
            "refund/SKILL.md": SKILL.encode(),
            "refund/examples.md": b"- two\n",
            "refund/logo.png": b"\x89PNG\r\n",
            "refund/references/new.md": b"# New\n",
        }
    deleted = client.put(
        "/api/skills/personal", json={"name": "refund", "skill_md": SKILL, "files": {"logo.png": None}}
    )
    assert deleted.status_code == 200 and deleted.json()["revision_number"] == 3
    assert [f["path"] for f in deleted.json()["files"]] == ["examples.md", "references/new.md"]


def test_a_new_skill_can_be_saved_with_files(client: TestClient) -> None:
    saved = client.put("/api/skills/personal", json={"name": "notes", "skill_md": SKILL, "files": {"a.md": "A\n"}})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["revision_number"], [f["path"] for f in saved.json()["files"]]) == (1, ["a.md"])


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({"../escape.md": "x"}, "cannot be stored"),
        ({"/abs.md": "x"}, "cannot be stored"),
        ({"SKILL.md": "x"}, "saved as `skill_md`"),
        ({"skill.md": "x"}, "saved as `skill_md`"),
        ({"logo.png": "x"}, "not a text file"),
        ({"Makefile": "x"}, "not a text file"),
        ({"missing.md": None}, "no file 'missing.md' to delete"),
    ],
)
def test_a_save_refuses_a_bad_file_with_the_reason_and_changes_nothing(
    client: TestClient, files: dict, reason: str
) -> None:
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode(), "logo.png": b"\x89"}))
    refused = client.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL, "files": files})
    assert refused.status_code == 422, refused.text
    assert reason in refused.json()["detail"]
    assert client.get("/api/skills/skill", params={"name": "refund"}).json()["revision_number"] == 1


def test_a_files_only_save_passes_listing_fields_that_did_not_change(tagged_client: TestClient) -> None:
    text = skill_md_with('  tags: "Dev, Data, Docs, HR"\n')
    tagged_client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": text.encode()}))
    saved = tagged_client.put("/api/skills/personal", json={"name": "refund", "skill_md": text, "files": {"a.md": "A"}})
    assert saved.status_code == 200, saved.text


def check_of(c: TestClient, name: str) -> dict:
    answer = c.get("/api/skills/personal/publish/check", params={"name": name})
    assert answer.status_code == 200, answer.text
    PublishCheckResponse.model_validate(answer.json())
    return answer.json()


def test_the_publish_check_refuses_a_merged_submission_but_not_an_open_one(
    publishing_client: TestClient, db_conn, tenant
) -> None:
    c = publishing_client
    c.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    assert c.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 201
    assert check_of(c, "refund")["refusal"] is None
    set_submission_state(db_conn, tenant, "alice", "refund", "merged")
    merged = check_of(c, "refund")
    assert (merged["kind"], merged["refusal"]) == (None, "merged")
    assert "merged" in merged["reason"]
    assert c.post("/api/skills/personal/publish", json={"name": "refund"}).status_code == 409


@pytest.mark.parametrize(
    ("name", "description", "rule"),
    [
        ("pr_review", "Reviews.", "underscore"),
        ("pr--review", "Reviews.", "double_hyphen"),
        ("claude-review", "Reviews.", "reserved_word"),
        ("review", "x" * 1025, "description_too_long"),
    ],
    ids=["underscore", "double_hyphen", "reserved_word", "description_too_long"],
)
def test_the_publish_check_names_the_rule_a_skill_breaks(
    publishing_client: TestClient, name: str, description: str, rule: str
) -> None:
    text = f"---\ndescription: {description}\n---\n\nRead the diff.\n"
    assert publishing_client.put("/api/skills/personal", json={"name": name, "skill_md": text}).status_code == 200
    answer = check_of(publishing_client, name)
    assert (answer["refusal"], answer["rule"]) == ("not_publishable", rule)
    assert check_of(publishing_client, "ghost")["rule"] is None


def test_the_publish_check_takes_a_name_of_at_most_64_characters(publishing_client: TestClient) -> None:
    long = publishing_client.get("/api/skills/personal/publish/check", params={"name": "a" * 65})
    assert long.status_code == 422
    empty = publishing_client.get("/api/skills/personal/publish/check", params={"name": ""})
    assert empty.status_code == 422


def test_the_publish_check_of_another_users_skill_is_not_found(publishing_as) -> None:
    with publishing_as("alice") as alice:
        alice.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
        assert check_of(alice, "refund")["refusal"] is None
    with publishing_as("bob") as bob:
        assert check_of(bob, "refund")["refusal"] == "not_found"


STALE = "This skill changed in another window. Reload it and try again."


def test_a_save_from_a_stale_revision_is_a_409_and_changes_nothing(client: TestClient) -> None:
    files = {"SKILL.md": SKILL.encode(), "examples.md": b"- one\n"}
    loaded = client.post("/api/skills/import", json=files_payload("refund", files)).json()["revision"]
    first = client.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL, "base_revision": loaded})
    assert first.status_code == 200, first.text
    second = client.put(
        "/api/skills/personal",
        json={"name": "refund", "skill_md": SKILL.replace("$0.", "$0!"), "base_revision": loaded},
    )
    assert second.status_code == 409 and second.json()["detail"] == STALE
    assert client.get("/api/skills/skill", params={"name": "refund"}).json()["revision"] == first.json()["revision"]


def test_a_save_after_a_rename_in_another_window_does_not_bring_the_old_name_back(client: TestClient) -> None:
    files = {"SKILL.md": NAMED.encode(), "examples.md": b"- one\n"}
    loaded = client.post("/api/skills/import", json=files_payload("refund", files)).json()["revision"]
    assert client.post("/api/skills/personal/rename", json={"name": "refund", "new_name": "money"}).status_code == 200

    for body in ({}, {"new_name": "cash"}):
        stale = client.put(
            "/api/skills/personal", json={"name": "refund", "skill_md": NAMED, "base_revision": loaded, **body}
        )
        assert stale.status_code == 409 and stale.json()["detail"] == STALE
    personal = [s["name"] for s in client.get("/api/skills").json()["skills"] if s["namespace"] == "personal"]
    assert personal == ["money"]
    assert client.get("/api/skills/file", params={"name": "money", "path": "examples.md"}).status_code == 200


def test_a_save_from_a_revision_that_was_deleted_does_not_create_the_skill(client: TestClient) -> None:
    loaded = client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()})).json()
    assert client.delete("/api/skills/personal", params={"name": "refund"}).status_code == 204
    stale = client.put(
        "/api/skills/personal", json={"name": "refund", "skill_md": SKILL, "base_revision": loaded["revision"]}
    )
    assert stale.status_code == 409 and stale.json()["detail"] == STALE
    assert all(s["namespace"] != "personal" for s in client.get("/api/skills").json()["skills"])


def test_a_save_without_a_base_revision_still_overwrites_and_creates(client: TestClient) -> None:
    client.post("/api/skills/import", json=files_payload("refund", {"SKILL.md": SKILL.encode()}))
    for _ in range(2):
        assert client.put("/api/skills/personal", json={"name": "refund", "skill_md": SKILL}).status_code == 200
    assert client.get("/api/skills/skill", params={"name": "refund"}).json()["revision_number"] == 3
    assert client.put("/api/skills/personal", json={"name": "notes", "skill_md": SKILL}).status_code == 200


def test_a_company_skills_tags_keep_their_nullable_type_for_older_clients() -> None:
    from rb2.skills.responses import CompanySkillResponse

    tags = CompanySkillResponse.model_json_schema()["properties"]["tags"]
    assert {"type": "null"} in tags["anyOf"]


def test_the_publish_check_carries_the_longest_description_the_company_repos_take(
    publishing_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert check_of(publishing_client, "ghost")["max_description_chars"] == 1024
    monkeypatch.setattr("rb2.skills.submissions.MAX_PUBLISHED_DESCRIPTION_CHARS", 500)
    text = "---\ndescription: " + "x" * 501 + "\n---\n\nRead the diff.\n"
    assert publishing_client.put("/api/skills/personal", json={"name": "review", "skill_md": text}).status_code == 200
    answer = check_of(publishing_client, "review")
    assert (answer["rule"], answer["max_description_chars"]) == ("description_too_long", 500)
