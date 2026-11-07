"""The OpenAI Agents sub-agent driver and ``subagent_tool`` (ADR 0244), on the SDK's ``ScriptedModel``.

``Runner.run_streamed``, its tool loop and its output parsing run for real; only the model is the
SDK's own deterministic test double (``agents.testing``). Tracing is off, so nothing is exported.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from agents import Agent, AgentOutputSchema, FunctionTool, Runner, set_tracing_disabled
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.usage import Usage
from pydantic import BaseModel
from rb2.adapters.openai.subagents import OpenAISubagentDriver, subagent_driver, subagent_tool
from rb2.core.subagents import declare_subagent, driver_for
from rb2.core.tool_declaration import UNSPECIFIED
from subagent_helpers import assert_one_whole_run, served_turn, types


class Findings(BaseModel):
    headline: str
    sources: list[str] = []


@pytest.fixture(autouse=True)
def no_tracing():
    set_tracing_disabled(True)
    yield
    set_tracing_disabled(False)


def _answers(text: str, *, usage: Usage | None = None) -> ScriptedModel:
    return ScriptedModel([ModelStep(output=[assistant_message(text)], usage=usage or Usage(requests=1))])


def test_it_runs_an_openai_agents_agent_and_nothing_else() -> None:
    agent = Agent(name="r", model=_answers("x"))

    assert subagent_driver.accepts(agent)
    assert not subagent_driver.accepts(object())
    assert isinstance(driver_for(agent), OpenAISubagentDriver)
    assert declare_subagent(agent, name="r", description="R.").framework == "openai_agents"


def test_its_output_type_is_the_agents_text_by_default_and_unspecified_for_a_hand_written_schema() -> None:
    assert subagent_driver.output_type(Agent(name="a")) is str
    assert subagent_driver.output_type(Agent(name="a", output_type=Findings)) is Findings
    assert subagent_driver.output_type(Agent(name="a", output_type=AgentOutputSchema(Findings))) is UNSPECIFIED
    assert (
        declare_subagent(
            Agent(name="a", output_type=AgentOutputSchema(Findings)), name="a", description="A."
        ).output_schema
        is None
    )


async def test_a_run_streams_the_sdk_run_and_answers_with_its_structured_output() -> None:
    model = _answers(
        json.dumps({"headline": "Late spring", "sources": ["ipma"]}),
        usage=Usage(requests=1, input_tokens=5, output_tokens=3, total_tokens=8),
    )
    declaration = declare_subagent(
        Agent(name="researcher", model=model, output_type=Findings), name="researcher", description="Researches."
    )

    with served_turn() as turn:
        output = await declaration.run("Lisbon")

    assert output == Findings(headline="Late spring", sources=["ipma"])
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["framework"] == "openai_agents"
    assert "TEXT_MESSAGE_CONTENT" in types(envelopes)
    assert envelopes[-1]["event"]["result"] == {"headline": "Late spring", "sources": ["ipma"]}
    # the rendered prompt is the run's input
    assert model.first_call is not None and model.first_call.input == [{"content": "Lisbon", "role": "user"}]
    [row] = turn.billed
    assert (row["purpose"], row["agent_id"], row["input_tokens"], row["output_tokens"]) == (
        "subagent",
        "researcher",
        5,
        3,
    )


async def test_a_text_agent_answers_with_its_final_text() -> None:
    declaration = declare_subagent(Agent(name="w", model=_answers("late spring")), name="writer", description="W.")

    with served_turn() as turn:
        assert await declaration.run("when?") == "late spring"

    assert_one_whole_run(turn.envelopes(), name="writer")


async def test_a_failed_sdk_run_fails_the_sub_run_with_its_exception() -> None:
    class Upstream(Exception):
        pass

    declaration = declare_subagent(
        Agent(name="f", model=ScriptedModel([ModelStep.raise_error(Upstream("model unavailable"))])),
        name="flaky",
        description="Fails.",
    )

    with served_turn() as turn, pytest.raises(Upstream):
        await declaration.run("x")

    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="flaky", terminal="RUN_ERROR")
    assert envelopes[-1]["event"]["message"] == "Upstream: model unavailable"


async def test_a_cancelled_sub_run_cancels_the_sdks_background_run() -> None:
    entered = asyncio.Event()
    stopped: list[bool] = []

    async def stalls(call):
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append(True)
            raise
        return [assistant_message("never")]  # pragma: no cover

    declaration = declare_subagent(
        Agent(name="slow", model=ScriptedModel([ModelStep.respond(stalls)])), name="slow", description="Slow."
    )

    with served_turn():
        task = asyncio.create_task(declaration.run("x"))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The SDK's run task, and the cleanup it starts, wind down on later loop turns.
        for _ in range(200):
            if stopped and not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
                break
            await asyncio.sleep(0.01)

    assert stopped == [True]


# --- as a tool of an orchestrating OpenAI agent --------------------------------------------------


def _researcher() -> object:
    return declare_subagent(
        Agent(name="researcher", model=_answers('{"headline": "x"}'), output_type=Findings),
        name="researcher",
        description="Researches one question.",
    )


def test_as_a_tool_it_carries_the_declared_contract_not_one_the_sdk_infers() -> None:
    researcher = _researcher()

    tool = subagent_tool(researcher)

    assert isinstance(tool, FunctionTool)
    assert (tool.name, tool.description) == ("researcher", "Researches one question.")
    assert tool.params_json_schema == researcher.input_model.model_json_schema()
    assert tool.strict_json_schema is False


async def test_as_a_tool_its_run_names_the_delegating_call_and_answers_with_its_output_as_json() -> None:
    orchestrator_model = ScriptedModel(
        [[function_call("researcher", {"task": "dig"}, call_id="call-9")], [assistant_message("done")]]
    )
    orchestrator = Agent(name="o", model=orchestrator_model, tools=[subagent_tool(_researcher())])

    with served_turn() as turn:
        result = await Runner.run(orchestrator, "go")

    assert result.final_output == "done"
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["parentToolCallId"] == "call-9"
    assert envelopes[0]["input"] == {"task": "dig"}
    returned = orchestrator_model.last_call.input[-1]
    assert returned["type"] == "function_call_output" and returned["call_id"] == "call-9"
    assert json.loads(returned["output"]) == {"headline": "x", "sources": []}


async def test_as_a_tool_a_failed_run_is_a_failed_tool_call_the_model_is_told_about() -> None:
    flaky = declare_subagent(
        Agent(name="f", model=ScriptedModel([RuntimeError("down")])), name="flaky", description="Fails."
    )
    orchestrator_model = ScriptedModel(
        [[function_call("flaky", {"task": "x"}, call_id="call-1")], [assistant_message("sorry")]]
    )
    orchestrator = Agent(name="o", model=orchestrator_model, tools=[subagent_tool(flaky)])

    with served_turn() as turn:
        result = await Runner.run(orchestrator, "go")

    assert result.final_output == "sorry"
    assert orchestrator_model.last_call.input[-1]["output"] == "Tool flaky failed: RuntimeError"
    assert types(turn.envelopes())[-1] == "RUN_ERROR"
