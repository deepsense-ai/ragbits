"""rb2.ServeOptions: one typed set of serving settings for app.run() and app.fastapi()."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

import rb2
from rb2.serve import app as serve_app
from rb2.serve.options import ServeOptions, resolve_serve_options


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Record the keywords RagbitsApp.fastapi() hands the HTTP factory instead of building it."""
    seen: dict[str, Any] = {}

    def fake_build(**kwargs: Any) -> str:
        seen.clear()
        seen.update(kwargs)
        return "built"

    monkeypatch.setattr(serve_app, "build_fastapi_app", fake_build)
    return seen


def test_serve_options_is_public_and_typed():
    assert rb2.ServeOptions is ServeOptions
    assert "ServeOptions" in rb2.__all__
    options = rb2.ServeOptions(erase_usage="delete", cors_origins=["https://app.example"])
    assert options.cors_origins == ("https://app.example",)
    with pytest.raises(TypeError):
        rb2.ServeOptions("delete")  # type: ignore[misc]  # keyword-only


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"erase_usage": "shred"}, ValueError),
        ({"cors_origins": "https://app.example"}, TypeError),
        ({"cors_origins": [1]}, TypeError),
        ({"defer_title": "yes"}, TypeError),
    ],
)
def test_invalid_options_fail_at_construction(kwargs, error):
    with pytest.raises(error):
        ServeOptions(**kwargs)


def test_cors_origins_are_snapshotted():
    origins = ["https://a.example"]
    options = ServeOptions(cors_origins=origins)
    origins.append("https://b.example")
    assert options.cors_origins == ("https://a.example",)


def test_unset_fields_are_left_to_the_server_defaults():
    assert resolve_serve_options(None, {}) == {}
    assert resolve_serve_options(ServeOptions(), {"erase_usage": None, "defer_title": None}) == {}
    # An explicit empty allowlist is a setting, not an omission.
    assert resolve_serve_options(ServeOptions(cors_origins=[]), {}) == {"cors_origins": ()}
    assert resolve_serve_options(ServeOptions(defer_title=False), {}) == {"defer_title": False}


def test_direct_keyword_wins_over_options():
    options = ServeOptions(erase_usage="delete", defer_title=True)
    resolved = resolve_serve_options(options, {"erase_usage": "tombstone", "defer_title": None})
    assert resolved == {"erase_usage": "tombstone", "defer_title": True}


def test_resolution_rejects_wrong_shapes():
    with pytest.raises(TypeError, match="ServeOptions"):
        resolve_serve_options({"erase_usage": "delete"}, {})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="db_path"):
        resolve_serve_options(None, {"db_path": "x"})


def test_fastapi_passes_only_set_options(captured):
    app = rb2.create_app()
    assert app.fastapi(adapters={}, extensions={}) == "built"
    for name in ("erase_usage", "cors_origins", "persistence_policy", "defer_title", "memory_cipher"):
        assert name not in captured, name  # the factory's own default applies

    app.fastapi(adapters={}, extensions={}, options=ServeOptions(erase_usage="delete", cors_origins=[]))
    assert captured["erase_usage"] == "delete"
    assert captured["cors_origins"] == ()
    assert "defer_title" not in captured


def test_fastapi_direct_keywords_keep_working_and_take_precedence(captured):
    app = rb2.create_app()
    app.fastapi(adapters={}, extensions={}, erase_usage="delete", cors_origins=["https://a.example"])
    assert captured["erase_usage"] == "delete"
    assert captured["cors_origins"] == ["https://a.example"]

    options = ServeOptions(erase_usage="delete", cors_origins=["https://b.example"])
    app.fastapi(adapters={}, extensions={}, options=options, erase_usage="tombstone")
    assert captured["erase_usage"] == "tombstone"
    assert captured["cors_origins"] == ("https://b.example",)


def test_run_hands_options_to_fastapi(monkeypatch: pytest.MonkeyPatch):
    served: dict[str, Any] = {}
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda asgi, **kwargs: served.update(asgi=asgi, **kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    app = rb2.create_app()
    received: list[ServeOptions | None] = []
    monkeypatch.setattr(app, "fastapi", lambda *, options=None: received.append(options) or "asgi")

    options = ServeOptions(erase_usage="delete")
    app.run(port=8123, options=options)
    assert received == [options]
    assert served["asgi"] == "asgi"
    assert served["port"] == 8123


def test_run_rejects_wrong_options_before_serving(monkeypatch: pytest.MonkeyPatch):
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda *args, **kwargs: pytest.fail("must not serve")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    with pytest.raises(TypeError, match="ServeOptions"):
        rb2.create_app().run(options={"erase_usage": "delete"})  # type: ignore[arg-type]
