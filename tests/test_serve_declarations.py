"""Explicit feature declaration (ADR 0104): a declared-only feature is inert until the main file
declares it, the declaration is what its ``configure`` reads, and a declaration nothing serves
fails the build."""

from __future__ import annotations

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.extension import Extension
from rb2.core.registration import clear_registry
from rb2.web import extension as web_extension


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    clear_registry()
    for name in ("RAGBITS_DISABLE_EXTENSIONS", "RAGBITS_AGGREGATE_URL", "RAGBITS_AGGREGATE_TOKEN", "RAGBITS_FRONTEND_DIST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    yield
    clear_registry()


def _declared_only_feature() -> tuple[Extension, dict]:
    """The shape an in-scope feature's entry point returns: inert until declared."""
    state: dict = {"options": None}

    def configure(app) -> None:
        state["options"] = app.declaration("memory")

    def config() -> dict:
        if state["options"] is None:
            return {"enabled": False}
        return {"enabled": True, **state["options"]}

    return Extension(id="memory", configure=configure, config=config), state


def test_an_installed_but_undeclared_feature_publishes_itself_off(db_conn):
    ext, state = _declared_only_feature()
    server = rb2.create_app().fastapi(db=db_conn, extensions={"memory": ext, "web": web_extension()})
    assert state["options"] is None
    with TestClient(server) as client:
        assert client.get("/api/config").json()["features"]["memory"] == {"enabled": False}


def test_a_declaration_reaches_configure_and_turns_the_feature_on(db_conn):
    ext, state = _declared_only_feature()
    app = rb2.create_app().declare("memory", max_items=50)
    assert app.declaration("memory") == {"max_items": 50}
    assert app.declaration("skills") is None
    server = app.fastapi(db=db_conn, extensions={"memory": ext, "web": web_extension()})
    assert state["options"] == {"max_items": 50}
    with TestClient(server) as client:
        assert client.get("/api/config").json()["features"]["memory"] == {"enabled": True, "max_items": 50}


def test_a_declaration_is_a_copy_both_ways():
    app = rb2.create_app().declare("memory", tags=["a"])
    app.declaration("memory")["tags"].append("b")  # type: ignore[index]
    assert app.declaration("memory") == {"tags": ["a"]}
    app.declare("memory", tags=["c"])  # the last declaration wins, whole
    assert app.declarations() == {"memory": {"tags": ["c"]}}


def test_a_declaration_nothing_serves_fails_the_build(db_conn):
    app = rb2.create_app().declare("memory")
    with pytest.raises(ValueError, match="declares feature\\(s\\) no enabled extension serves: memory"):
        app.fastapi(db=db_conn, extensions={})

    # Through discovery too: nothing installed here serves "memory", and a disabled one would
    # not either — the declaration is refused before any extension is configured.
    app = rb2.create_app().declare("memory").disable("memory")
    with pytest.raises(ValueError, match="no enabled extension serves: memory"):
        app.fastapi(db=db_conn)


def test_declare_validates_the_id():
    with pytest.raises(ValueError, match="invalid extension id"):
        rb2.create_app().declare("Memory-Feature")
