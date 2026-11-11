"""The ``/api/skills`` routes: the caller's own skills, and only those (ADR 0118, ADR 0054).

Identity comes from the principal; a name rides the query or the body; a missing skill and
someone else's read the same. The import route is a trust boundary — a bundle is client-supplied
and its body ends up in a served agent's prompt — so most of what is asserted is what it refuses.
"""

from __future__ import annotations

import base64
import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rb2.core.extension import discover_extensions
from rb2.serve.app import build_fastapi_app
from rb2.skills import MAX_PERSONAL_SKILLS, skills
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
    assert shipped["body"] == "Be brief." and shipped["skill_md"] is None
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
