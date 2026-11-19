"""Declaration options and real feature activation: the extension owns defaults and configuration,
while the host refuses declarations that resolve to no extension."""

from __future__ import annotations

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.extension import Extension
from rb2.core.registration import clear_registry
from rb2.web import WebChannel


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    clear_registry()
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
    server = rb2.create_app().fastapi(db=db_conn, extensions={"memory": ext, "web": WebChannel().extension()})
    assert state["options"] is None
    with TestClient(server) as client:
        assert client.get("/api/config").json()["features"]["memory"] == {"enabled": False}


def test_a_declaration_reaches_configure_and_turns_the_feature_on(db_conn):
    ext, state = _declared_only_feature()
    app = rb2.create_app().declare("memory", max_items=50)
    assert app.declaration("memory") == {"max_items": 50}
    assert app.declaration("skills") is None
    server = app.fastapi(db=db_conn, extensions={"memory": ext, "web": WebChannel().extension()})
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


@pytest.mark.parametrize("mode", ["installed", "configured", "declared", "disabled", "environment-disabled"])
def test_search_activation_uses_its_factory_and_disable_switches(db_conn, monkeypatch, mode):
    from rb2.search import search
    from rb2.serve import configuration
    from rb2.serve.routes import api_endpoints

    # Actual shipped factories, not a synthetic declared-only extension. The declaration API
    # cannot silently pretend to apply an option this feature does not consume.
    monkeypatch.setattr(
        configuration,
        "discover_extensions",
        lambda: {
            "search": search(conversation_limit=20, result_limit=5),
            "web": WebChannel().extension(),
        },
    )
    app = rb2.create_app()
    if mode == "configured":
        app.use(search(conversation_limit=20, result_limit=2))
    elif mode == "declared":
        app.declare("search", result_limit=2)
    elif mode == "disabled":
        app.disable("search")
    elif mode == "environment-disabled":
        monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", "search")
    server = app.fastapi(db=db_conn)
    endpoints = set(api_endpoints(server.routes))
    with TestClient(server) as client:
        features = client.get("/api/config").json()["features"]
        if mode in {"disabled", "environment-disabled"}:
            assert "search" not in features
            assert ("/api/search", "GET") not in endpoints
        else:
            assert features["search"]["enabled"] is True
            assert features["search"]["result_limit"] == (2 if mode == "configured" else 5)
            assert ("/api/search", "GET") in endpoints
