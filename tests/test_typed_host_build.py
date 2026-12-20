from __future__ import annotations

import inspect
from dataclasses import fields
from typing import get_type_hints

import pytest
import rb2
from rb2.serve.app import build_fastapi_app
from rb2.serve.application import RagbitsApp


def test_host_signature_covers_public_builder_options() -> None:
    signature = inspect.signature(RagbitsApp.fastapi)
    assert not any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())
    public = set(inspect.signature(build_fastapi_app).parameters) - {"_application"}
    # The app expands ServeOptions into existing builder keywords before delegating.
    assert set(signature.parameters) - {"self"} == public | {"options"}
    assert get_type_hints(RagbitsApp.fastapi)["options"] == rb2.ServeOptions | None
    assert {field.name for field in fields(rb2.ServeOptions)} <= public
    assert all(
        parameter.annotation is not inspect.Parameter.empty
        for name, parameter in signature.parameters.items()
        if name != "self"
    )


def test_misspelled_option_fails_before_opening_resources() -> None:
    with pytest.raises(TypeError, match="defer_titel"):
        rb2.create_app().fastapi(defer_titel=True)


def test_conflicting_database_options_fail_before_factory_runs(db) -> None:
    opened = []

    def factory():
        opened.append(True)
        return db

    with pytest.raises(ValueError, match="either db or db_factory"):
        rb2.create_app().fastapi(db=db, db_factory=factory)
    assert not opened


def test_epilogue_declaration_defaults_and_explicit_overrides() -> None:
    app = rb2.create_app()
    app.set_epilogue(budget_s=19, classify_inline=True)
    inherited = app.fastapi(extensions={})
    overridden = app.fastapi(extensions={}, epilogue_budget_s=3, classify_inline=False)
    assert inherited.state.lifecycle.runtime.epilogue_budget_s == 19
    assert inherited.state.configuration.classify_inline is True
    assert overridden.state.lifecycle.runtime.epilogue_budget_s == 3
    assert overridden.state.configuration.classify_inline is False
