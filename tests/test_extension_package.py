"""A project's extensions package: one file per configured extension, every file loaded
by ``rb2.load_extensions`` into ``app.configure``."""

from __future__ import annotations

import itertools
import textwrap
from pathlib import Path

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.db import Database
from rb2.serve import configuration

_packages = itertools.count()


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "RAGBITS_DISABLE_EXTENSIONS",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_AGGREGATE_TOKEN",
        "RAGBITS_FRONTEND_DIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})


PROBE = """\
from fastapi import APIRouter
from rb2.ext import Extension, Server

router = APIRouter()


@router.get("/api/{id}")
async def probe() -> dict:
    return {{"id": "{id}"}}


extension = Extension("{id}", server=Server(routers=[router]))
"""


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Write a package of ``{module: source}`` under a fresh name and return that name."""
    monkeypatch.syspath_prepend(str(tmp_path))

    def write(files: dict[str, str]) -> str:
        name = f"project_extensions_{next(_packages)}"
        root = tmp_path / name
        root.mkdir()
        (root / "__init__.py").write_text('"""One file per extension."""\n')
        for module, source in files.items():
            (root / f"{module}.py").write_text(textwrap.dedent(source))
        return name

    return write


def test_every_file_is_one_entry_in_name_order(package) -> None:
    name = package({"zeta": PROBE.format(id="zeta"), "alpha": PROBE.format(id="alpha"), "_helpers": "VALUE = 1\n"})
    entries = rb2.load_extensions(name)
    assert [entry.id for entry in entries] == ["alpha", "zeta"]


def test_the_entries_configure_the_app(package, tmp_path: Path) -> None:
    name = package({"alpha": PROBE.format(id="alpha"), "beta": 'import rb2\nextension = rb2.disabled("beta")\n'})
    app = rb2.create_app().configure(rb2.load_extensions(name))
    with TestClient(app.fastapi(db_factory=lambda: Database.open(tmp_path / "x.redb"))) as client:
        assert client.get("/api/alpha").json() == {"id": "alpha"}


def test_a_file_without_an_extension_fails_naming_the_file(package) -> None:
    name = package({"search": "LIMIT = 20\n"})
    with pytest.raises(ValueError, match=r"search\.py defines no `extension`"):
        rb2.load_extensions(name)


def test_a_file_binding_something_else_fails_naming_the_file(package) -> None:
    name = package({"search": "extension = {'result_limit': 20}\n"})
    with pytest.raises(TypeError, match=r"search\.py: `extension` is a dict"):
        rb2.load_extensions(name)


def test_two_files_configuring_one_extension_fail(package) -> None:
    name = package({"one": PROBE.format(id="probe"), "two": 'import rb2\nextension = rb2.disabled("probe")\n'})
    with pytest.raises(ValueError, match="'probe' is configured twice"):
        rb2.load_extensions(name)


def test_a_module_is_not_a_package(package) -> None:
    name = package({"alpha": PROBE.format(id="alpha")})
    with pytest.raises(TypeError, match="not a package"):
        rb2.load_extensions(f"{name}.alpha")


def test_catalogs_cannot_silently_replace_another_files_extension(package):
    source = "from rb2.connections import connections\nextension = connections()\n"
    name = package({"one": source, "two": source})
    with pytest.raises(ValueError, match=r"'connections' is configured twice: .*one.py and .*two.py"):
        rb2.load_extensions(name)
