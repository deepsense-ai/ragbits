"""Typed user settings: ``settings(form=Model)`` and handlers that annotate ``settings: Model``.

Both are opt-in. A dict form and an unannotated (or ``dict``-annotated) handler keep the exact
behavior they had before; adapters still pass the published dict, and registration turns it into
the model only for a handler that asked for one.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

import pytest
import rb2
import rb2.settings
from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator
from rb2.core.registration import _agent_function, typed_settings


class Preferences(BaseModel):
    tone: Literal["friendly", "concise"] = Field("friendly", title="Tone")
    cite_sources: bool = True
    max_sources: int = 3

    @field_validator("max_sources")
    @classmethod
    def _small(cls, value: int) -> int:
        if value > 10:
            raise ValueError("at most 10")
        return value


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tone: str = "friendly"


class Required(BaseModel):
    name: str


async def _nothing():
    return
    yield  # pragma: no cover — an empty async iterator


def _call(fn: Any, settings: Any) -> Any:
    seen: dict = {}
    wrapped = _agent_function(fn(seen), "helpdesk")
    wrapped(user_input="hi", agui_history=[], agent_history=[], user_context=None, settings=settings)
    return seen["settings"]


def _typed(seen: dict):
    def handler(user_input, settings: Preferences):
        seen["settings"] = settings
        return _nothing()

    return handler


def _untyped(seen: dict):
    def handler(user_input, settings: dict):
        seen["settings"] = settings
        return _nothing()

    return handler


# --- the extension factory ---------------------------------------------------------------------


def test_a_model_class_form_is_the_same_as_its_json_schema():
    by_model = rb2.settings.settings(form=Preferences)
    by_schema = rb2.settings.settings(form=Preferences.model_json_schema())
    by_model.configure(rb2.create_app())
    by_schema.configure(rb2.create_app())

    assert by_model.server.config() == by_schema.server.config()
    assert set(by_model.server.config()["form"]["properties"]) == {"tone", "cite_sources", "max_sources"}


def test_a_dict_form_is_still_accepted_and_none_is_still_off():
    off = rb2.settings.settings(form=None)
    off.configure(rb2.create_app())
    assert off.server.config() == {"enabled": False}


@pytest.mark.parametrize("form", [Preferences(), BaseModel, RootModel[int], "tone", 3])
def test_anything_but_a_model_class_or_a_schema_is_refused(form):
    with pytest.raises(TypeError, match="settings form"):
        rb2.settings.settings(form=form)


def test_a_model_instance_is_refused_with_a_hint():
    with pytest.raises(TypeError, match="not an instance"):
        rb2.settings.settings(form=Preferences())


# --- handler injection -------------------------------------------------------------------------


def test_an_annotated_handler_receives_a_validated_model():
    settings = _call(_typed, {"tone": "concise"})

    assert isinstance(settings, Preferences)
    assert settings == Preferences(tone="concise")


def test_missing_fields_take_the_model_defaults():
    assert _call(_typed, {}) == Preferences()


def test_a_dict_annotated_handler_still_receives_the_dict():
    assert _call(_untyped, {"tone": "concise"}) == {"tone": "concise"}


def test_a_handler_taking_every_input_by_kwargs_still_receives_the_dict():
    seen: dict = {}

    def handler(**kwargs):
        seen["settings"] = kwargs["settings"]
        return _nothing()

    wrapped = _agent_function(handler, "helpdesk")
    wrapped(user_input="hi", agui_history=[], agent_history=[], user_context=None, settings={"tone": "x"})
    assert seen["settings"] == {"tone": "x"}


def test_a_full_signature_handler_with_a_typed_annotation_is_wrapped():
    seen: dict = {}

    def handler(user_input, agui_history, agent_history, user_context, settings: Preferences):
        seen["settings"] = settings
        return _nothing()

    wrapped = _agent_function(handler, "helpdesk")
    assert wrapped is not handler
    wrapped(user_input="hi", agui_history=[], agent_history=[], user_context=None, settings={})
    assert seen["settings"] == Preferences()


def test_an_unresolvable_string_annotation_keeps_the_dict_and_says_so(caplog):
    seen: dict = {}

    def handler(user_input, settings: NotDefinedAnywhere):  # noqa: F821 — deliberately unresolvable
        seen["settings"] = settings
        return _nothing()

    with caplog.at_level("WARNING", logger="serve"):
        wrapped = _agent_function(handler, "helpdesk")
    wrapped(user_input="hi", agui_history=[], agent_history=[], user_context=None, settings={"tone": "x"})
    assert seen["settings"] == {"tone": "x"}
    assert "agent 'helpdesk'" in caplog.text
    assert "NotDefinedAnywhere" in caplog.text


def _optional_union(user_input, settings: Preferences | None):
    return _nothing()


def _optional_typing(user_input, settings: Optional[Preferences]):  # noqa: UP045 — the spelling under test
    return _nothing()


@pytest.mark.parametrize("handler", [_optional_union, _optional_typing])
def test_an_optional_model_annotation_receives_the_model(handler):
    wrapped = _agent_function(handler, "helpdesk")
    assert wrapped.settings_model is Preferences


def test_a_model_defined_in_the_enclosing_function_resolves_through_the_closure():
    class Local(BaseModel):
        tone: str = "friendly"

    seen: dict = {}

    def handler(user_input, settings: Local):
        seen["settings"] = settings
        seen["model"] = Local
        return _nothing()

    wrapped = _agent_function(handler, "helpdesk")
    wrapped(user_input="hi", agui_history=[], agent_history=[], user_context=None, settings={"tone": "x"})
    assert seen["settings"] == Local(tone="x")


# --- validation of the published values --------------------------------------------------------


def test_a_value_the_model_refuses_falls_back_to_its_default_and_keeps_the_rest():
    """The JSON Schema form cannot express a validator; one refused field must not cost the others."""
    settings = typed_settings(Preferences, {"tone": "concise", "max_sources": 99})

    assert settings == Preferences(tone="concise")


def test_an_undeclared_key_is_dropped_for_a_model_that_forbids_extras():
    """Without the extension, a client's raw forwarded values can carry anything."""
    assert typed_settings(Strict, {"tone": "brief", "is_admin": True}) == Strict(tone="brief")


def test_a_required_field_nobody_saved_names_the_agent():
    with pytest.raises(ValueError, match="'helpdesk'.*give every field a default"):
        typed_settings(Required, {}, agent="helpdesk")


def test_a_non_mapping_reads_as_no_settings():
    assert typed_settings(Preferences, None) == Preferences()


def test_a_model_instance_passes_through():
    prefs = Preferences(tone="concise")
    assert typed_settings(Preferences, prefs) is prefs


async def test_typed_settings_reach_an_imperative_handler_in_an_offline_turn():
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel
    from rb2.adapters.pydantic import stream_run
    from rb2.testing import TestClient

    def reply(user_input, settings: Preferences):
        agent = Agent(TestModel(custom_output_text=f"{settings.tone} {settings.max_sources}"))
        return stream_run(agent.run_stream_events(user_input))

    app = rb2.create_app(discover_extensions=False)
    app.use(rb2.settings.settings(form=Preferences))
    app.add_agent(handler=reply, name="helpdesk", roster=rb2.Roster.only("settings"))
    async with TestClient(app) as client:
        turn = await client.send("hello", forwarded_props={"user_settings": {"tone": "concise", "max_sources": 99}})
        assert turn.text == "concise 3"
