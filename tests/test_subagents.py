"""Sub-agents in core: the declaration, one run's envelopes, nesting, billing, capture.

Every run here goes through a scripted :class:`SubagentDriver` handed in as ``driver=``, so no SDK,
model or network is involved: what is under test is core's own seam — what ``declare_subagent``
refuses and builds, and what ``SubagentDeclaration.run`` puts on the turn's outbox around whatever
the driver yields.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import rb2
from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from rb2.core.subagents import (
    SUBAGENT_EVENT,
    SubagentDeclaration,
    SubagentDriver,
    SubagentOutcome,
    SubagentTask,
    capture_subagent_events,
    declare_subagent,
    driver_for,
)
from rb2.core.tool_declaration import UNSPECIFIED
from rb2.core.tools import current_tool_call_id, tool_call_scope
from rb2.core.turn_events import TurnEvents, reset_turn_events, set_turn_events
from rb2.core.usage import bind_llm_call_sink, reset_llm_call_sink

# --- a scripted driver --------------------------------------------------------------------------


class Findings(BaseModel):
    headline: str
    sources: list[str] = []


Body = Callable[[str, str], AsyncIterator[BaseEvent | SubagentOutcome]]


class ScriptedDriver:
    """A ``SubagentDriver`` whose run is whatever ``body(prompt, name)`` yields."""

    framework = "scripted"

    def __init__(self, body: Body | None = None, *, output: Any = Findings) -> None:
        self.body = body or _says_and_answers
        self._output = output
        self.prompts: list[str] = []
        self.closed = 0

    def accepts(self, agent: Any) -> bool:
        return agent == "scripted-agent"

    def output_type(self, agent: Any) -> Any:
        return self._output

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        self.prompts.append(prompt)
        try:
            async for item in self.body(prompt, name):
                yield item
        finally:
            self.closed += 1


def _text(message_id: str, text: str) -> list[BaseEvent]:
    return [
        TextMessageStartEvent(message_id=message_id, role="assistant"),
        TextMessageContentEvent(message_id=message_id, delta=text),
        TextMessageEndEvent(message_id=message_id),
    ]


async def _says_and_answers(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
    for event in _text("m1", f"working on {prompt}"):
        yield event
    yield SubagentOutcome(
        output=Findings(headline=f"done: {prompt}"),
        llm_calls=[{"provider": "fake", "model": "m", "input_tokens": 3, "output_tokens": 2}],
    )


def _declare(driver: SubagentDriver | None = None, **options: Any) -> SubagentDeclaration:
    options.setdefault("name", "researcher")
    options.setdefault("description", "Researches one question.")
    return declare_subagent("scripted-agent", driver=driver or ScriptedDriver(), **options)


@pytest.fixture
def turn():
    """A served turn's outbox and billing sink, as the runtime binds them."""
    outbox = TurnEvents(thread_id="thread-1", run_id="turn-run")
    billed: list[dict[str, Any]] = []
    events_token = set_turn_events(outbox)
    sink_token = bind_llm_call_sink(billed.extend)
    try:
        yield outbox, billed
    finally:
        reset_llm_call_sink(sink_token)
        reset_turn_events(events_token)


def _envelopes(outbox: TurnEvents) -> list[dict[str, Any]]:
    items = outbox.take()
    assert all(isinstance(item, CustomEvent) and item.name == SUBAGENT_EVENT for item in items)
    return [item.value for item in items]


def _types(envelopes: list[dict[str, Any]]) -> list[str]:
    return [envelope["event"]["type"] for envelope in envelopes]


# --- the declaration ----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["", "has space", "dot.ted", "a/b", "x" * 65])
def test_a_name_the_console_could_not_route_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="invalid sub-agent name"):
        _declare(name=name)


def test_the_default_input_is_one_task_string_in_a_closed_model_named_after_the_sub_agent() -> None:
    declaration = _declare()

    model = declaration.input_model
    assert model.__name__ == "researcherInput"
    assert issubclass(model, SubagentTask)
    assert list(model.model_fields) == ["task"]
    assert model.model_config["extra"] == "forbid"
    with pytest.raises(ValidationError):
        model.model_validate({"task": "x", "smuggled": 1})
    assert declaration.input_model.model_json_schema()["required"] == ["task"]


def test_a_declared_input_type_is_closed_even_when_the_application_left_it_open() -> None:
    class Question(BaseModel):
        model_config = ConfigDict(extra="allow", str_strip_whitespace=True)
        question: str
        depth: int = 1

    declaration = _declare(input_type=Question, name="asker")

    model = declaration.input_model
    assert model.__name__ == "askerInput"
    assert issubclass(model, Question)
    assert model.model_config["extra"] == "forbid"
    assert model.model_config["str_strip_whitespace"] is True  # the rest of its config is kept
    assert model.model_validate({"question": "  why?  "}).question == "why?"
    with pytest.raises(ValidationError):
        model.model_validate({"question": "why", "extra": True})
    # the class the application wrote is left as it was
    assert Question.model_config["extra"] == "allow"


def test_an_input_type_that_is_not_a_model_class_is_refused() -> None:
    with pytest.raises(TypeError, match="input_type must be a Pydantic model class"):
        _declare(input_type=dict)  # type: ignore[arg-type]


def test_an_input_schema_some_adapter_could_not_offer_fails_the_declaration() -> None:
    class Loose(BaseModel):
        blob: Any

    with pytest.raises(ValueError, match="cannot be offered as a tool on every adapter"):
        _declare(input_type=Loose)


def test_the_output_schema_is_the_drivers_output_type_and_none_when_unspecified() -> None:
    typed = _declare()
    assert typed.output_schema is not None
    assert set(typed.output_schema["properties"]) == {"headline", "sources"}

    untyped = _declare(driver=ScriptedDriver(output=UNSPECIFIED))
    assert untyped.output_schema is None

    text = _declare(driver=ScriptedDriver(output=str))
    assert text.output_schema == {"type": "string"}


def test_the_tool_declaration_and_console_listing_carry_one_contract() -> None:
    declaration = _declare(label="Researcher")

    tool = declaration.tool_declaration()
    assert (tool.name, tool.description, tool.annotations.title) == (
        "researcher",
        "Researches one question.",
        "Researcher",
    )
    assert tool.parameters == declaration.input_model.model_json_schema()
    assert tool.output_schema == declaration.output_schema
    assert declaration.wire() == {
        "name": "researcher",
        "label": "Researcher",
        "description": "Researches one question.",
        "framework": "scripted",
        "input_schema": declaration.input_model.model_json_schema(),
        "output_schema": declaration.output_schema,
    }


def test_an_input_is_taken_as_a_task_string_a_mapping_keywords_or_a_model() -> None:
    declaration = _declare()
    Input = declaration.input_model

    assert declaration.validate_input("look it up") == Input(task="look it up")
    assert declaration.validate_input({"task": "map"}) == Input(task="map")
    assert declaration.validate_input(task="keywords") == Input(task="keywords")
    assert declaration.validate_input(SubagentTask(task="base model")) == Input(task="base model")
    given = Input(task="as is")
    assert declaration.validate_input(given) is given
    assert declaration.validate_input(given, task="overridden") == Input(task="overridden")
    with pytest.raises(TypeError, match="cannot take a int"):
        declaration.validate_input(42)
    with pytest.raises(ValidationError):
        declaration.validate_input({"task": "x", "unknown": 1})


def test_a_task_string_is_refused_by_a_sub_agent_that_takes_no_task() -> None:
    class Question(BaseModel):
        question: str

    declaration = _declare(input_type=Question)

    with pytest.raises(TypeError, match="takes researcherInput, not a task string"):
        declaration.validate_input("why?")


def test_the_prompt_is_the_task_the_applications_rendering_or_the_input_as_json() -> None:
    class Question(BaseModel):
        question: str

    assert _declare().render_prompt(SubagentTask(task="the task")) == "the task"
    typed = _declare(input_type=Question)
    assert typed.render_prompt(typed.validate_input(question="why?")) == '{\n  "question": "why?"\n}'
    rendered = _declare(input_type=Question, prompt=lambda value: f"Q: {value.question}")
    assert rendered.render_prompt(rendered.validate_input(question="why?")) == "Q: why?"


def test_no_installed_adapter_runs_an_unknown_object_and_the_error_names_driver() -> None:
    with pytest.raises(TypeError, match="pass driver= to supply one"):
        driver_for(object())
    with pytest.raises(TypeError, match="cannot run a object as a sub-agent"):
        driver_for(object(), framework="pydantic_ai")


def test_the_app_registers_sub_agents_in_order_and_refuses_a_second_of_one_name() -> None:
    app = rb2.RagbitsApp()
    first = app.subagent("scripted-agent", name="a", description="A.", driver=ScriptedDriver())
    declared = _declare(name="b")

    assert app.subagent(declared) is declared
    assert app.subagents() == [first, declared]
    with pytest.raises(ValueError, match="already registered"):
        app.subagent(declared)
    with pytest.raises(TypeError, match="as it is"):
        app.subagent(_declare(name="c"), label="Relabelled")
    with pytest.raises(TypeError, match="needs name= and description="):
        app.subagent("scripted-agent", name="d", driver=ScriptedDriver())


# --- one run --------------------------------------------------------------------------------------


async def test_a_run_streams_a_whole_wrapped_ag_ui_run_into_the_turn(turn) -> None:
    outbox, _ = turn
    declaration = _declare(label="Researcher")

    output = await declaration.run("Lisbon")

    assert output == Findings(headline="done: Lisbon")
    envelopes = _envelopes(outbox)
    assert _types(envelopes) == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]
    run_id = envelopes[0]["runId"]
    assert all(envelope["runId"] == run_id and envelope["name"] == "researcher" for envelope in envelopes)
    start = envelopes[0]
    # The run's start and end carry their own time, for the per-run analytics grain.
    lifecycle = (start["event"], envelopes[-1]["event"])
    assert all(isinstance(event.pop("timestamp"), int) for event in lifecycle)
    assert start["event"] == {
        "type": "RUN_STARTED",
        "threadId": "thread-1",
        "runId": run_id,
        "parentRunId": "turn-run",
    }
    assert (start["label"], start["framework"], start["input"]) == ("Researcher", "scripted", {"task": "Lisbon"})
    assert "parentToolCallId" in start and start["parentToolCallId"] is None
    # only the start carries the run's metadata
    assert all(set(envelope) == {"runId", "name", "event"} for envelope in envelopes[1:])
    assert envelopes[-1]["event"] == {
        "type": "RUN_FINISHED",
        "threadId": "thread-1",
        "runId": run_id,
        "result": {"headline": "done: Lisbon", "sources": []},
    }


async def test_each_run_has_its_own_id(turn) -> None:
    outbox, _ = turn
    declaration = _declare()

    await declaration.run("one")
    await declaration.run("two")

    run_ids = {envelope["runId"] for envelope in _envelopes(outbox)}
    assert len(run_ids) == 2


async def test_a_run_under_a_tool_call_names_it_as_the_delegating_call(turn) -> None:
    outbox, _ = turn

    with tool_call_scope("call-7"):
        await _declare().run("x")
        assert current_tool_call_id() == "call-7"
    assert current_tool_call_id() is None

    assert _envelopes(outbox)[0]["parentToolCallId"] == "call-7"


async def test_lifecycle_events_a_driver_yields_are_core_s_and_dropped(turn) -> None:
    outbox, _ = turn

    async def body(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield RunStartedEvent(thread_id="sdk", run_id="sdk-run")
        yield TextMessageContentEvent(message_id="m", delta="hi")
        yield RunErrorEvent(message="not really")
        yield RunFinishedEvent(thread_id="sdk", run_id="sdk-run")
        yield SubagentOutcome(output="ok")

    await _declare(ScriptedDriver(body, output=str)).run("x")

    assert _types(_envelopes(outbox)) == ["RUN_STARTED", "TEXT_MESSAGE_CONTENT", "RUN_FINISHED"]


async def test_a_failed_run_streams_a_screened_run_error_and_raises_what_the_sdk_raised(turn) -> None:
    outbox, billed = turn

    class ProviderDown(Exception):
        pass

    async def body(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield TextMessageContentEvent(message_id="m", delta="trying")
        raise ProviderDown("upstream refused key sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD " + "x" * 600)

    driver = ScriptedDriver(body)
    with pytest.raises(ProviderDown):
        await _declare(driver).run("x")

    envelopes = _envelopes(outbox)
    assert _types(envelopes) == ["RUN_STARTED", "TEXT_MESSAGE_CONTENT", "RUN_ERROR"]
    message = envelopes[-1]["event"]["message"]
    assert message.startswith("ProviderDown: upstream refused key ")
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in message
    assert len(message) == 500 and message.endswith("…")
    assert billed == []
    assert driver.closed == 1


async def test_a_driver_that_ends_without_an_outcome_fails_the_run(turn) -> None:
    outbox, _ = turn

    async def body(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield TextMessageContentEvent(message_id="m", delta="hi")

    with pytest.raises(RuntimeError, match="without an output"):
        await _declare(ScriptedDriver(body)).run("x")

    last = _envelopes(outbox)[-1]["event"]
    assert last["type"] == "RUN_ERROR"
    assert "without an output" in last["message"]


async def test_a_cancelled_run_closes_the_drivers_stream_and_ends_with_no_terminal(turn) -> None:
    outbox, _ = turn
    started = asyncio.Event()

    async def body(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield TextMessageContentEvent(message_id="m", delta="hi")
        started.set()
        await asyncio.Event().wait()
        yield SubagentOutcome(output="never")  # pragma: no cover

    driver = ScriptedDriver(body, output=str)
    task = asyncio.create_task(_declare(driver).run("x"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert driver.closed == 1
    # the turn's end, not the sub-run, says what became of it (the fold marks it cancelled)
    assert _types(_envelopes(outbox)) == ["RUN_STARTED", "TEXT_MESSAGE_CONTENT"]


async def test_its_model_calls_bill_the_turn_as_sub_agent_calls_under_its_name(turn) -> None:
    _, billed = turn

    async def body(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield SubagentOutcome(
            output="ok",
            llm_calls=[
                {"model": "a", "input_tokens": 1},
                {"model": "b", "purpose": "grading", "agent_id": "critic"},
            ],
        )

    await _declare(ScriptedDriver(body, output=str)).run("x")

    assert billed == [
        {"model": "a", "input_tokens": 1, "purpose": "subagent", "agent_id": "researcher"},
        {"model": "b", "purpose": "grading", "agent_id": "critic"},
    ]


async def test_outside_a_turn_a_run_simply_runs() -> None:
    driver = ScriptedDriver()

    output = await _declare(driver).run(task="alone")

    assert output == Findings(headline="done: alone")
    assert driver.prompts == ["alone"]


async def test_a_validated_input_reaches_the_sdk_agent_as_its_rendered_prompt(turn) -> None:
    class Question(BaseModel):
        question: str
        depth: int = 1

    driver = ScriptedDriver()
    declaration = _declare(driver, input_type=Question, prompt=lambda value: f"{value.question} (depth {value.depth})")

    await declaration.run({"question": "why"}, depth=3)

    assert driver.prompts == ["why (depth 3)"]
    assert _envelopes(turn[0])[0]["input"] == {"question": "why", "depth": 3}


async def test_direct_and_tool_runs_validate_aliased_input_once() -> None:
    class Question(BaseModel):
        place: str = Field(alias="placeName")

        @field_validator("place")
        @classmethod
        def emphasize(cls, value: str) -> str:
            return value + "!"

    driver = ScriptedDriver()
    declaration = _declare(driver, input_type=Question, prompt=lambda value: value.place)
    await declaration.run({"placeName": "Rome"})
    await declaration.tool_spec().handler(placeName="Rome")
    given = Question(placeName="Paris")
    assert declaration.validate_input(given) is given
    await declaration.run(given)
    await declaration.run(given, placeName="Lyon")
    assert driver.prompts == ["Rome!", "Rome!", "Paris!", "Lyon!"]


def test_model_input_cannot_smuggle_extra_values_into_a_closed_declaration() -> None:
    class OpenQuestion(BaseModel):
        model_config = ConfigDict(extra="allow")
        question: str

    declaration = _declare(input_type=OpenQuestion)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        declaration.validate_input(OpenQuestion(question="why?", extra=True))


# --- nesting --------------------------------------------------------------------------------------


def _orchestrating(inner: SubagentDeclaration, *, under_call: str | None = None) -> ScriptedDriver:
    """A driver whose run delegates to ``inner`` once, from a tool call of its own when ``under_call``."""

    async def body(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield TextMessageContentEvent(message_id="outer", delta="delegating")
        seen_call = current_tool_call_id()
        with tool_call_scope(under_call):
            found = await inner.run(f"part of {prompt}")
        yield SubagentOutcome(output={"inner": found.headline, "saw_call": seen_call})

    return ScriptedDriver(body, output=dict)


async def test_a_sub_agent_that_calls_a_sub_agent_carries_its_run_inside_its_own(turn) -> None:
    outbox, billed = turn
    inner = _declare(name="inner")
    outer = _declare(_orchestrating(inner), name="outer")

    with tool_call_scope("turn-call"):
        output = await outer.run("plan")

    # the outer run's code serves none of the turn's tool calls
    assert output == {"inner": "done: part of plan", "saw_call": None}
    envelopes = _envelopes(outbox)
    assert all(envelope["name"] == "outer" for envelope in envelopes)
    assert _types(envelopes) == ["RUN_STARTED", "TEXT_MESSAGE_CONTENT", *["CUSTOM"] * 5, "RUN_FINISHED"]
    outer_run = envelopes[0]["runId"]
    assert envelopes[0]["parentToolCallId"] == "turn-call"

    nested = [envelope["event"] for envelope in envelopes if envelope["event"]["type"] == "CUSTOM"]
    assert {event["name"] for event in nested} == {SUBAGENT_EVENT}
    inner_envelopes = [event["value"] for event in nested]
    assert _types(inner_envelopes) == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]
    inner_start = inner_envelopes[0]
    assert inner_start["name"] == "inner"
    assert inner_start["event"]["parentRunId"] == outer_run
    assert inner_start["parentToolCallId"] is None
    assert inner_start["runId"] != outer_run
    # both runs bill the turn, each under its own name
    assert [row["agent_id"] for row in billed] == ["inner"]
    assert all(row["purpose"] == "subagent" for row in billed)


async def test_a_nested_run_names_the_outer_sub_agent_s_own_tool_call(turn) -> None:
    outbox, _ = turn
    inner = _declare(name="inner")
    outer = _declare(_orchestrating(inner, under_call="outer-call"), name="outer")

    await outer.run("plan")

    nested = [e["event"]["value"] for e in _envelopes(outbox) if e["event"]["type"] == "CUSTOM"]
    assert nested[0]["parentToolCallId"] == "outer-call"


async def test_a_failed_nested_run_ends_both_runs_in_run_error(turn) -> None:
    outbox, _ = turn

    async def broken(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        raise LookupError("nothing found")
        yield  # pragma: no cover

    inner = _declare(ScriptedDriver(broken), name="inner")
    outer = _declare(_orchestrating(inner), name="outer")

    with pytest.raises(LookupError):
        await outer.run("plan")

    envelopes = _envelopes(outbox)
    assert _types(envelopes)[-1] == "RUN_ERROR"
    nested = [e["event"]["value"] for e in envelopes if e["event"]["type"] == "CUSTOM"]
    assert _types(nested) == ["RUN_STARTED", "RUN_ERROR"]
    assert nested[-1]["event"]["message"] == "LookupError: nothing found"


# --- the console's capture ------------------------------------------------------------------------


async def test_captured_events_are_the_runs_own_unwrapped_and_nothing_reaches_the_turn(turn) -> None:
    outbox, billed = turn
    inner = _declare(name="inner")
    outer = _declare(_orchestrating(inner), name="outer")

    with capture_subagent_events() as events:
        await outer.run("plan")

    assert outbox.take() == []
    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "TEXT_MESSAGE_CONTENT",
        *["CUSTOM"] * 5,
        "RUN_FINISHED",
    ]
    # a nested run stays wrapped, as a turn would carry it
    assert all(event["name"] == SUBAGENT_EVENT for event in events if event["type"] == "CUSTOM")
    assert events[-1]["result"] == {"inner": "done: part of plan", "saw_call": None}
    # still billed to the turn it runs in, when there is one
    assert [row["agent_id"] for row in billed] == ["inner"]


async def test_a_capture_ends_with_its_block() -> None:
    with capture_subagent_events() as captured:
        await _declare().run("inside")
    await _declare().run("after")

    assert [event["type"] for event in captured][0] == "RUN_STARTED"
    assert len([event for event in captured if event["type"] == "RUN_STARTED"]) == 1


# --- as a tool ------------------------------------------------------------------------------------


async def test_as_a_tool_it_answers_with_its_output_as_json(turn) -> None:
    outbox, _ = turn
    spec = _declare(label="Researcher").tool_spec()

    assert spec.name == "researcher"
    assert spec.output_schema is not None
    with tool_call_scope("call-1"):
        result = await spec.handler(task="Lisbon")

    assert result == {"headline": "done: Lisbon", "sources": []}
    assert _envelopes(outbox)[0]["parentToolCallId"] == "call-1"


async def test_as_a_tool_a_failed_run_is_a_failed_tool_call_not_a_failed_turn(turn) -> None:
    async def broken(prompt: str, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        raise RuntimeError("key sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD leaked")
        yield  # pragma: no cover

    spec = _declare(ScriptedDriver(broken)).tool_spec()

    result = await spec.handler(task="x")

    assert isinstance(result, str) and "RuntimeError" in result
    assert "sk-proj" not in result
    assert spec.raw_handler is not None
    with pytest.raises(RuntimeError):
        await spec.raw_handler(task="x")


async def test_as_a_tool_its_arguments_are_checked_against_the_declared_input(turn) -> None:
    spec = _declare().tool_spec()

    result = await spec.handler(task="x", extra="nope")

    assert result == "Tool researcher was called with invalid arguments: extra: Extra inputs are not permitted"
    assert turn[0].take() == []  # refused before a run started
