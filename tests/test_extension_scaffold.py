"""Build the CLI's output and exercise the entry points shipped in the wheels."""

from __future__ import annotations

import asyncio
import html
import json
import re
import runpy
import subprocess
from importlib.metadata import distributions
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.db import Database, apply_schemas
from rb2.ext import Principal
from rb2.ext.http import get_principal
from rb2.ext.record import CONVERSATIONS, CORE_SCHEMA
from rb2.ext.scaffold import main
from rb2.ext.testing import conformance


def build_and_load(root: Path, module: str, group: str, name: str, monkeypatch: pytest.MonkeyPatch):
    subprocess.run(["uv", "build", "--wheel"], cwd=root, check=True)
    (wheel,) = (root / "dist").glob("*.whl")
    site = root / "site"
    with ZipFile(wheel) as archive:
        assert f"rb2/{module}/__init__.py" in archive.namelist()
        assert "rb2/__init__.py" not in archive.namelist()
        archive.extractall(site)

    # rb2 already extended its package path before the wheel was unpacked.
    monkeypatch.setattr(rb2, "__path__", [str(site / "rb2"), *rb2.__path__])
    (dist,) = distributions(path=[str(site)])
    (entry,) = dist.entry_points
    assert (entry.group, entry.name, entry.module) == (group, name, f"rb2.{module}")
    return entry.load()


@pytest.mark.parametrize("name", ["agui", "agui_react", "chat"])
def test_ui_cannot_shadow_core_package(tmp_path: Path, name: str) -> None:
    with pytest.raises(SystemExit, match="core web package"):
        main(["new", name, "--dir", str(tmp_path), "--ui"])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("ui", [False, True])
def test_extension_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ui: bool) -> None:
    name = "trip_notes" if ui else "plain_notes"
    extensions = tmp_path / "extensions"
    assert main(["new", name, "--dir", str(extensions), *(["--ui"] if ui else [])]) == 0
    root = extensions / ("rb2-" + name.replace("_", "-"))
    readme = (root / "README.md").read_text()
    if ui:
        assert "npm --prefix channels/web install" in readme
        assert "npm --prefix channels/web run build:runtime" in readme
        assert "uv build --wheel extensions/rb2-trip-notes" in readme
        assert "ui.modules.trip_notes" in readme
    else:
        assert "npm" not in readme
    factory = build_and_load(root, name, "rb2.extensions", name, monkeypatch)
    assert conformance(factory, entry_point=name) == []
    ext = factory(greeting="Welcome")
    if ui:
        assert ext.console.panel == "<h2>Trip notes</h2><p>Extension installed.</p>\n"
        surface = ext.surfaces["web"].ui_dir
        assert surface == root / "site/rb2/trip_notes/ui"
        assert (surface / "src/index.tsx").is_file()
        manifest = json.loads((surface / "package.json").read_text())
        assert manifest["name"] == "@ragbits/trip-notes"
        source = root / "src/rb2/trip_notes/ui"
        script = manifest["scripts"]["build"].split()[1]
        base = json.loads((surface / "tsconfig.json").read_text())["extends"]
        assert (source / script).resolve() == tmp_path / "channels/web/scripts/build-lib.mjs"
        assert (source / base).resolve() == tmp_path / "channels/web/tsconfig.plugin.json"
    else:
        assert not ext.surfaces

    db = Database.open(tmp_path / "test.redb")
    api = rb2.create_app().fastapi(db_factory=lambda: db, extensions={name: ext})
    api.dependency_overrides[get_principal] = lambda: Principal(user_id="alice", tenant_key="t")
    with TestClient(api) as client:
        with db.write_sync() as view:
            view.put(CONVERSATIONS, ("t", "mine/1"), {"user_id": "alice"})
            view.put(CONVERSATIONS, ("t", "other"), {"user_id": "bob"})
            view.put(CONVERSATIONS, ("t", "gone"), {"user_id": "alice", "status": "deleted"})
            view.put(CONVERSATIONS, ("different", "foreign"), {"user_id": "alice"})

        url = f"/api/{name}/notes"
        assert client.get(f"/api/{name}/greeting").json() == {"greeting": "Welcome"}
        for cid in ("other", "gone", "missing", "foreign"):
            assert client.post(url, json={"conversation_id": cid, "text": "x"}).status_code == 404
            assert client.get(f"{url}/{cid}").status_code == 404
        result = client.post(url, json={"conversation_id": "mine/1", "text": "aisle"})
        assert result.status_code == 200
        assert client.get(f"{url}/mine/1").json() == [result.json()]


def test_provider_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["new", "test_login", "--provider-of", "auth", "--dir", str(tmp_path)]) == 0
    provider = build_and_load(
        tmp_path / "rb2-auth-test-login", "auth_test_login", "rb2.auth.providers", "test_login", monkeypatch
    )
    assert provider() is None


async def test_tutorial_notes(tmp_path: Path) -> None:
    """Run the published smoke test and race two owner requests for the last slot."""
    page = Path(__file__).parents[1] / "website/pages/tutorial-build-extension.md"
    blocks = re.findall(r'<pre data-lang="python" data-file="server.py"><code>(.*?)</code>', page.read_text(), re.S)
    script = tmp_path / "server.py"
    script.write_text("\n\n".join(map(html.unescape, blocks)))
    example = runpy.run_path(str(script), run_name="__main__")
    ext = example["notes"](max_notes=1)
    assert conformance(ext, entry_point="notes") == []
    db = Database.open(tmp_path / "notes.redb")
    try:
        apply_schemas(db, {"core": CORE_SCHEMA, "notes": ext.data.schema})
        with db.write_sync() as view:
            view.put(CONVERSATIONS, ("t", "trip"), {"user_id": "alice"})
        owner = Principal(user_id="alice", tenant_key="t")
        settings = example["NotesSettings"](max_notes=1)

        async def pin(text: str):
            return await example["add_note"]("trip", example["NoteIn"](text=text), db, settings, owner)

        results = await asyncio.gather(pin("aisle"), pin("window"))
        assert sum(result["stored"] for result in results) == 1

        async def context(principal: Principal):
            ctx = SimpleNamespace(principal=principal, conversation_id="trip")
            return await ext.turn.capability.for_turn(ctx, db)

        assert not await context(Principal(user_id="bob", tenant_key="t"))
        assert not await context(Principal(user_id="alice", tenant_key="other"))
        (block,) = (await context(owner)).context
        assert block.data == (["aisle"] if results[0]["stored"] else ["window"])
        assert block.placement == "turn"
        await db.awrite(lambda view: ext.data.erasure.conversation(view, "t", "trip"), "notes")
        assert not await context(owner)
    finally:
        db.close()
