"""A dimension declared as data: the spec's bounds, and the classifier a spec builds.

Contract-only — no database, no serving layer, no network. Models are injected (``TestModel`` /
``FunctionModel``, both shipped by pydantic-ai) rather than named as strings, because naming one
would ask for an API key this suite must never need.
"""

from __future__ import annotations

import asyncio
import sys

import pytest
from pydantic import ValidationError
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from rb2.annotations import TurnText, classify_annotations
from rb2.annotations.llm import (
    EMPTY,
    AnnotationsDocument,
    DimensionSpec,
    build_all,
    build_annotator,
)

MODEL = "openai:gpt-4o-mini"  # never dialled: every test either injects a model or never classifies


def _spec(**overrides) -> DimensionSpec:
    base = {"name": "mood", "labels": ("happy", "neutral", "upset"), "prompt": "pick the mood"}
    return DimensionSpec(**{**base, **overrides})


def _install_model(monkeypatch, model) -> None:
    """Make every dimension built after this call talk to ``model`` instead of a named provider.

    ``build_annotator`` imports ``Agent`` inside the function and constructs it on first
    classification, so patching the class here reaches the agent no matter which model a spec names
    — and no test ever needs a provider key.
    """
    import pydantic_ai

    real = pydantic_ai.Agent

    def _injected(_model, **kwargs):
        return real(model, **kwargs)

    monkeypatch.setattr(pydantic_ai, "Agent", _injected)


# --- the spec's bounds ----------------------------------------------------------------------------


def test_a_spec_takes_the_shape_a_console_can_offer():
    spec = _spec(display_name="Mood", model=" anthropic:claude ", phase="before", multi_label=True, version="7")
    assert spec.model == "anthropic:claude", "a model is stripped, so a stray space is not a new model"
    assert spec.prompt == "pick the mood"
    assert spec.enabled is True and spec.input == "message"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "Mood"}, "must be lower-case"),
        ({"name": "9mood"}, "must be lower-case"),
        ({"name": "m" * 65}, "must be lower-case"),
        ({"labels": ("only",)}, "between 2 and 64 labels"),
        ({"labels": ("a", "a")}, "must be unique"),
        ({"labels": ("a", "B")}, "must be lower-case"),
        ({"prompt": "   "}, "needs a prompt"),
        ({"prompt": "x" * 8001}, "at most 8000 characters"),
        ({"display_name": "d" * 121}, "at most 120 characters"),
        ({"model": "m" * 201}, "at most 200 characters"),
        ({"version": "v1"}, "must be 1 to 9 digits"),
        ({"phase": "sometime"}, "phase"),
        ({"input": "everything"}, "input"),
    ],
)
def test_a_malformed_spec_is_refused_where_it_is_declared(overrides, message):
    """Validation is the trust boundary (ADR 0010): the closed set has to be well-formed before a
    turn ever runs, so every refusal happens here rather than per classification."""
    with pytest.raises(ValidationError, match=message):
        _spec(**overrides)


def test_an_unknown_field_is_refused_rather_than_ignored():
    """A record written by a newer writer must not be silently half-read."""
    with pytest.raises(ValidationError):
        DimensionSpec(name="mood", labels=("a", "b"), prompt="p", sentiment=True)


def test_a_document_refuses_two_dimensions_with_one_name():
    with pytest.raises(ValidationError, match="must be unique"):
        AnnotationsDocument(dimensions=[_spec(), _spec(prompt="other")])


def test_a_document_round_trips_through_plain_json():
    """The document crosses a process boundary — it is written by the launcher and read by an
    instance — so dumping and re-validating must be the identity."""
    document = AnnotationsDocument(revision=4, dimensions=[_spec(), _spec(name="topic", labels=("a", "b"))])
    assert AnnotationsDocument.model_validate(document.model_dump()) == document


def test_the_empty_document_is_what_an_unconfigured_agent_reads():
    assert EMPTY.revision == 0 and EMPTY.dimensions == ()
    assert build_all(EMPTY, default_model=MODEL) == {}


# --- the classifier a spec builds ------------------------------------------------------------------


async def _run(annotator, text: TurnText):
    return await classify_annotations({"mood": annotator}, text, annotator.phase, conversation_id="c")


def test_a_single_label_dimension_returns_one_label(monkeypatch):
    spec = _spec()
    _install_model(monkeypatch, TestModel())
    annotator = build_annotator(spec, default_model=MODEL)

    applied = asyncio.run(_run(annotator, TurnText(user_text="I am fine", assistant_text="")))

    assert applied["mood"].labels == ["happy"], "TestModel picks the first value of the closed set"
    assert applied["mood"].payload == {"main": "happy"}, "a single-label dimension stores only `main`"
    assert applied["mood"].version == "1"


def test_a_multi_label_dimension_returns_the_primary_first(monkeypatch):
    """`ranked_labels` reads element 0 as dominant, so the flattening order is load-bearing."""

    def reply(messages, info: AgentInfo):
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        args = {"main": "upset", "additional": ["neutral"]}
        return ModelResponse(parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=args)])

    spec = _spec(multi_label=True)
    _install_model(monkeypatch, FunctionModel(reply))
    annotator = build_annotator(spec, default_model=MODEL)

    applied = asyncio.run(_run(annotator, TurnText(user_text="this is broken", assistant_text="")))

    assert applied["mood"].labels == ["upset", "neutral"]
    assert applied["mood"].payload == {"main": "upset", "additional": ["neutral"]}


def test_a_conversation_dimension_reads_the_transcript(monkeypatch):
    """A dimension that judges a shift needs the thread, not the latest message alone."""
    seen: list[str] = []

    def reply(messages, info: AgentInfo):
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        seen.append(messages[-1].parts[-1].content)
        return ModelResponse(parts=[ToolCallPart(tool_name=info.output_tools[0].name, args={"response": "happy"})])

    _install_model(monkeypatch, FunctionModel(reply))
    annotator = build_annotator(_spec(input="conversation"), default_model=MODEL)

    text = TurnText(user_text="latest", assistant_text="", conversation="first\nlatest")
    applied = asyncio.run(_run(annotator, text))

    assert seen == ["first\nlatest"]
    # Assert the label too: `seen` alone would still pass if the classification then failed, since
    # classify_annotations swallows a failure per dimension by contract.
    assert applied["mood"].labels == ["happy"]


def test_an_empty_message_is_no_call_at_all(monkeypatch):
    """ "Nothing to classify" is absence, not a label — and must not cost a model call."""
    calls = []

    def reply(messages, info: AgentInfo):
        calls.append(messages)
        raise AssertionError("must not be called")

    _install_model(monkeypatch, FunctionModel(reply))
    annotator = build_annotator(_spec(), default_model=MODEL)

    applied = asyncio.run(_run(annotator, TurnText(user_text="   ", assistant_text="")))

    assert applied == {} and calls == []


def test_a_classifier_failure_skips_only_its_own_dimension(monkeypatch):
    """Best-effort by contract: a configured dimension an operator broke — or a key nobody set —
    must not take the rest of the taxonomy, or the turn, with it."""

    def boom(messages, info: AgentInfo):
        raise RuntimeError("no API key, refusal, whatever")

    _install_model(monkeypatch, FunctionModel(boom))
    broken = build_annotator(_spec(), default_model=MODEL)
    from rb2.annotations import Annotator

    fine = Annotator(labels=("en",), classify=lambda t: "en")

    applied = asyncio.run(
        classify_annotations({"mood": broken, "lang": fine}, TurnText(user_text="hi", assistant_text=""), "after")
    )

    assert set(applied) == {"lang"}


def test_a_slow_classifier_is_abandoned_rather_than_holding_the_turn(monkeypatch):
    """Nobody editing a prompt in a console is watching what it costs every turn, so the ceiling is
    the module's. A timeout is an ordinary failure: that dimension is absent, the rest apply."""
    import rb2.annotations.llm as llm

    async def never(messages, info: AgentInfo):
        await asyncio.sleep(10)

    monkeypatch.setattr(llm, "CLASSIFY_TIMEOUT_S", 0.05)
    _install_model(monkeypatch, FunctionModel(never))
    annotator = build_annotator(_spec(), default_model=MODEL)

    applied = asyncio.run(_run(annotator, TurnText(user_text="hi", assistant_text="")))

    assert applied == {}


# --- building a whole document ---------------------------------------------------------------------


def test_build_all_skips_a_disabled_dimension(monkeypatch):
    _install_model(monkeypatch, TestModel())
    document = AnnotationsDocument(dimensions=[_spec(), _spec(name="topic", labels=("a", "b"), enabled=False)])

    assert sorted(build_all(document, default_model=MODEL)) == ["mood"]


def test_build_all_keeps_the_dimensions_it_can_build(monkeypatch, caplog):
    """One broken dimension must not cost an agent the rest of its taxonomy."""
    import rb2.annotations.llm as llm

    real = llm.build_annotator

    def explode(spec, *, default_model):
        if spec.name == "broken":
            raise ValueError("nope")
        return real(spec, default_model=default_model)

    _install_model(monkeypatch, TestModel())
    monkeypatch.setattr(llm, "build_annotator", explode)
    document = AnnotationsDocument(dimensions=[_spec(name="broken", labels=("a", "b")), _spec()])

    with caplog.at_level("ERROR", logger="rb2.annotations"):
        built = build_all(document, default_model=MODEL)

    assert sorted(built) == ["mood"]
    assert "'broken'" in caplog.text


def test_without_an_llm_client_the_message_names_the_install(monkeypatch, caplog):
    """The reference agent image ships no LLM client, so this is the line an operator will meet
    first: it must say what to install rather than leaving a silent empty taxonomy."""
    monkeypatch.setitem(sys.modules, "pydantic_ai", None)
    document = AnnotationsDocument(dimensions=[_spec()])

    with caplog.at_level("ERROR", logger="rb2.annotations"):
        built = build_all(document, default_model=MODEL)

    assert built == {}
    assert "rb2-annotations[llm]" in caplog.text
    assert sum(record.levelname == "ERROR" for record in caplog.records) == 1, "one line, not one per dimension"
