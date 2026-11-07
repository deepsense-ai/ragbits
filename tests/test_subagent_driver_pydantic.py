"""The Pydantic AI sub-agent driver and ``subagent_tool`` (ADR 0244), on ``TestModel`` / ``FunctionModel``.

The SDK runs for real — ``run_stream_events``, its tool loop, its output validation — with the
model replaced by the SDK's own offline stand-ins.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, ToolOutput
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from rb2.adapters.pydantic.subagents import PydanticSubagentDriver, subagent_driver, subagent_tool
from rb2.core.subagents import declare_subagent, driver_for
from rb2.core.tool_declaration import UNSPECIFIED
from subagent_helpers import assert_one_whole_run, served_turn, types


def _streamed_text(answer):
    """A ``FunctionModel`` a sub-run can stream from: ``answer(messages)`` is its text, or it raises."""

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        yield answer(messages)

    return FunctionModel(stream_function=stream)


class Findings(BaseModel):
    headline: str
    sources: list[str] = []


def test_it_runs_a_pydantic_ai_agent_and_nothing_else() -> None:
    agent = Agent(TestModel())

    assert subagent_driver.accepts(agent)
    assert not subagent_driver.accepts(object())
    assert isinstance(driver_for(agent), PydanticSubagentDriver)
    assert declare_subagent(agent, name="r", description="R.").framework == "pydantic_ai"


@pytest.mark.parametrize(
    "declared, expected",
    [
        (str, str),
        (Findings, Findings),
        (list[Findings], list[Findings]),
        ([Findings, str], UNSPECIFIED),
        (ToolOutput(Findings), UNSPECIFIED),
    ],
)
def test_its_output_type_is_the_agents_when_it_has_a_schema(declared, expected) -> None:
    assert subagent_driver.output_type(Agent(TestModel(), output_type=declared)) == expected


async def test_a_run_streams_the_sdk_run_and_answers_with_its_structured_output() -> None:
    declaration = declare_subagent(
        Agent(TestModel(), output_type=Findings), name="researcher", description="Researches.", label="Researcher"
    )
    assert declaration.output_schema is not None and declaration.output_schema["required"] == ["headline"]

    with served_turn() as turn:
        output = await declaration.run("Lisbon")

    assert isinstance(output, Findings)
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["framework"] == "pydantic_ai"
    assert envelopes[0]["input"] == {"task": "Lisbon"}
    assert envelopes[-1]["event"]["result"] == output.model_dump(mode="json")
    # the SDK's own run is translated, not just its answer
    assert "TOOL_CALL_START" in types(envelopes)
    assert turn.billed and all(
        (row["purpose"], row["agent_id"], row["model"]) == ("subagent", "researcher", "test") for row in turn.billed
    )


async def test_a_text_agent_streams_its_tokens_and_answers_in_text() -> None:
    declaration = declare_subagent(
        Agent(TestModel(custom_output_text="late spring")), name="writer", description="Writes."
    )

    with served_turn() as turn:
        output = await declaration.run("when?")

    assert output == "late spring"
    kinds = types(turn.envelopes())
    assert kinds[0] == "RUN_STARTED" and kinds[-1] == "RUN_FINISHED"
    assert "TEXT_MESSAGE_CONTENT" in kinds


async def test_the_prompt_reaches_the_model() -> None:
    seen: list[str] = []

    def answer(messages: list[ModelMessage]) -> str:
        seen.extend(part.content for part in messages[-1].parts if hasattr(part, "content"))
        return "ok"

    declaration = declare_subagent(Agent(_streamed_text(answer)), name="echo", description="Echoes.")

    await declaration.run("the exact task")

    assert "the exact task" in seen


async def test_a_failed_sdk_run_fails_the_sub_run_with_the_sdks_own_exception() -> None:
    class Upstream(Exception):
        pass

    def answer(messages: list[ModelMessage]) -> str:
        raise Upstream("model unavailable")

    declaration = declare_subagent(Agent(_streamed_text(answer)), name="flaky", description="Fails.")

    with served_turn() as turn, pytest.raises(Upstream):
        await declaration.run("x")

    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="flaky", terminal="RUN_ERROR")
    assert envelopes[-1]["event"]["message"] == "Upstream: model unavailable"
    assert turn.billed == []


# --- as a tool of an orchestrating Pydantic AI agent ---------------------------------------------


def _delegates_once(tool_name: str, arguments: dict, *, call_id: str = "call-42"):
    """A model that calls ``tool_name`` once, then answers with what the tool returned."""

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returned = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if not returned:
            return ModelResponse(parts=[ToolCallPart(tool_name, arguments, tool_call_id=call_id)])
        content = returned[-1].content
        return ModelResponse(parts=[TextPart(content if isinstance(content, str) else json.dumps(content))])

    return FunctionModel(model)


async def test_as_a_tool_its_run_names_the_delegating_call_and_answers_with_its_output() -> None:
    researcher = declare_subagent(
        Agent(TestModel(), output_type=Findings), name="researcher", description="Researches one question."
    )
    tool = subagent_tool(researcher)
    orchestrator = Agent(_delegates_once("researcher", {"task": "dig"}), tools=[tool])

    with served_turn() as turn:
        result = await orchestrator.run("plan a trip")

    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["parentToolCallId"] == "call-42"
    assert envelopes[0]["input"] == {"task": "dig"}
    # the orchestrating model got the structured output back as JSON
    assert json.loads(result.output) == envelopes[-1]["event"]["result"]


def test_as_a_tool_the_model_sees_the_declared_contract() -> None:
    researcher = declare_subagent(
        Agent(TestModel(), output_type=Findings), name="researcher", description="Researches one question."
    )

    tool = subagent_tool(researcher)

    assert tool.name == "researcher"
    assert tool.description == "Researches one question."
    assert tool.function_schema.json_schema == researcher.input_model.model_json_schema()


async def test_as_a_tool_a_failed_run_is_a_tool_result_and_the_orchestrator_carries_on() -> None:
    def broken(messages: list[ModelMessage]) -> str:
        raise RuntimeError("down")

    flaky = declare_subagent(Agent(_streamed_text(broken)), name="flaky", description="Fails.")
    orchestrator = Agent(_delegates_once("flaky", {"task": "x"}), tools=[subagent_tool(flaky)])

    with served_turn() as turn:
        result = await orchestrator.run("go")

    assert result.output == "Tool flaky failed: RuntimeError"
    assert types(turn.envelopes())[-1] == "RUN_ERROR"


async def test_as_a_tool_invalid_arguments_never_start_a_run() -> None:
    researcher = declare_subagent(Agent(TestModel()), name="researcher", description="R.")
    orchestrator = Agent(_delegates_once("researcher", {"task": "x", "smuggled": 1}), tools=[subagent_tool(researcher)])

    with served_turn() as turn:
        result = await orchestrator.run("go")

    assert "invalid arguments" in result.output
    assert turn.envelopes() == []
