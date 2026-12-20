"""The ragbits v1 sub-agent driver and ``subagent_tool``, on a scripted model.

A real ``ragbits.agents.Agent`` runs — its prompt, tool loop, hooks and streaming — over the scripted
:class:`FakeLLM` that ``test_ragbits_real_agent`` drives the adapter with. Which call delegated
(``parentToolCallId``) is not asserted here: how the ragbits tool learns it is changing separately.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import BaseModel, Field, field_validator
from ragbits.agents import Agent
from ragbits.agents.hooks import create_confirmation_hook
from ragbits.core.prompt import Prompt
from rb2.adapters.ragbits.subagents import RagbitsSubagentDriver, subagent_driver, subagent_tool
from rb2.core.subagents import declare_subagent, driver_for
from subagent_helpers import assert_one_whole_run, served_turn, types
from test_ragbits_real_agent import USAGE, FakeLLM


class Findings(BaseModel):
    headline: str
    sources: list[str] = []


class Question(BaseModel):
    question: str


class ResearchPrompt(Prompt[Question, Findings]):
    system_prompt = "Research the question."
    user_prompt = "{{ question }}"


class TextPrompt(Prompt[Question, str]):
    system_prompt = "Answer briefly."
    user_prompt = "{{ question }}"


class AliasedQuestion(BaseModel):
    question: str = Field(alias="query")

    @field_validator("question")
    @classmethod
    def emphasize(cls, text: str) -> str:
        return text + "!"


class AliasedPrompt(Prompt[AliasedQuestion, str]):
    system_prompt = "Answer briefly."
    user_prompt = "{{ question }}"


async def _streamed(agent: Agent, prompt: str) -> str:
    """Run a v1 agent the way the adapter does (streamed, where the scripted model plays tool calls)."""
    handle = agent.run_streaming(prompt)
    async for _ in handle:
        pass
    return handle.content


def _says(*texts: str) -> FakeLLM:
    return FakeLLM([[{"response": text}, USAGE] for text in texts])


# --- what it runs -------------------------------------------------------------------------------


def test_it_runs_a_v1_agent_and_nothing_else() -> None:
    agent = Agent(llm=_says(), prompt="Terse.")

    assert subagent_driver.accepts(agent)
    assert not subagent_driver.accepts(object())
    assert isinstance(driver_for(agent), RagbitsSubagentDriver)
    assert declare_subagent(agent, name="r", description="R.").framework == "ragbits"


def test_its_output_type_is_its_prompt_class_s_else_text() -> None:
    assert subagent_driver.output_type(Agent(llm=_says(), prompt="Terse.")) is str
    assert subagent_driver.output_type(Agent(llm=_says(), prompt=ResearchPrompt)) is Findings
    assert subagent_driver.output_type(Agent(llm=_says(), prompt=TextPrompt)) is str


# --- a run --------------------------------------------------------------------------------------


async def test_a_text_agent_runs_on_the_task_and_answers_in_text() -> None:
    llm = _says("late spring")
    declaration = declare_subagent(Agent(llm=llm, prompt="Terse."), name="writer", description="Writes.")

    with served_turn() as turn:
        output = await declaration.run("when?")

    assert output == "late spring"
    assert llm.seen_prompts == [[{"role": "system", "content": "Terse."}, {"role": "user", "content": "when?"}]]
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="writer")
    assert envelopes[0]["framework"] == "ragbits"
    assert types(envelopes)[1:-1] == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]
    assert envelopes[-1]["event"]["result"] == "late spring"
    [row] = turn.billed
    assert (row["purpose"], row["agent_id"], row["input_tokens"], row["output_tokens"]) == ("subagent", "writer", 10, 2)


async def test_a_prompt_class_agent_takes_its_input_model_and_answers_with_its_parsed_output() -> None:
    llm = _says(json.dumps({"headline": "Late spring", "sources": ["ipma"]}))
    declaration = declare_subagent(
        Agent(llm=llm, prompt=ResearchPrompt), name="researcher", description="R.", input_type=Question
    )
    assert declaration.output_schema is not None and declaration.output_schema["title"] == "Findings"

    with served_turn() as turn:
        output = await declaration.run(question="best month for Lisbon?")

    assert output == Findings(headline="Late spring", sources=["ipma"])
    assert llm.seen_prompts[0][-1] == {"role": "user", "content": "best month for Lisbon?"}
    envelopes = turn.envelopes()
    assert envelopes[0]["input"] == {"question": "best month for Lisbon?"}
    assert envelopes[-1]["event"]["result"] == {"headline": "Late spring", "sources": ["ipma"]}


async def test_a_prompt_class_receives_the_validated_model_once() -> None:
    llm = _says("one", "two", "three")
    declaration = declare_subagent(
        Agent(llm=llm, prompt=AliasedPrompt), name="ask", description="Ask.", input_type=AliasedQuestion
    )
    assert await declaration.run(query="direct") == "one"
    assert await declaration.run(AliasedQuestion(query="model")) == "two"
    assert await declaration.tool_spec().handler(query="tool") == "three"
    assert [prompt[-1]["content"] for prompt in llm.seen_prompts] == ["direct!", "model!", "tool!"]


async def test_an_explicit_prompt_still_controls_the_sdk_input() -> None:
    llm = _says("ok")
    declaration = declare_subagent(
        Agent(llm=llm, prompt=TextPrompt),
        name="ask",
        description="Ask.",
        input_type=Question,
        prompt=lambda value: json.dumps({"question": value.question.upper()}),
    )
    assert await declaration.run(question="ask") == "ok"
    assert llm.seen_prompts[0][-1]["content"] == "ASK"


async def test_a_prompt_class_agent_declared_without_its_input_type_is_refused_naming_the_fix() -> None:
    llm = _says("never")
    declaration = declare_subagent(Agent(llm=llm, prompt=ResearchPrompt), name="researcher", description="R.")

    with served_turn() as turn, pytest.raises(TypeError, match="declare it with input_type=Question"):
        await declaration.run("best month?")

    assert llm.seen_prompts == []
    assert types(turn.envelopes()) == ["RUN_STARTED", "RUN_ERROR"]


async def test_a_run_writes_nothing_back_to_the_declared_agent() -> None:
    agent = Agent(llm=_says("one", "two"), prompt="Terse.", keep_history=True)
    declaration = declare_subagent(agent, name="writer", description="W.")

    assert await declaration.run("first") == "one"
    assert await declaration.run("second") == "two"

    assert agent.history == []
    assert agent.keep_history is True


async def test_concurrent_runs_of_one_declared_agent_each_answer_their_own_task() -> None:
    class Echo(FakeLLM):
        async def _call_streaming(self, prompt, options, tools=None, tool_choice=None):
            asked = prompt.chat[-1]["content"]
            await asyncio.sleep(0)  # let the other run interleave

            async def gen():
                yield {"response": f"answer to {asked}"}
                yield USAGE

            return gen()

    declaration = declare_subagent(Agent(llm=Echo([]), prompt="Terse."), name="echo", description="E.")

    with served_turn():
        answers = await asyncio.gather(*(declaration.run(f"q{index}") for index in range(5)))

    assert answers == [f"answer to q{index}" for index in range(5)]


async def test_a_tool_the_sub_agent_calls_streams_inside_its_run() -> None:
    def weather(city: str) -> str:
        """Get the weather.

        Args:
            city: the city
        """
        return f"18C in {city}"

    llm = FakeLLM(
        [
            [{"tool_calls": [{"id": "c1", "type": "function", "name": "weather", "arguments": '{"city": "Lisbon"}'}]}],
            [{"response": "It is 18C."}, USAGE],
        ]
    )
    declaration = declare_subagent(Agent(llm=llm, prompt="Terse.", tools=[weather]), name="w", description="W.")

    with served_turn() as turn:
        assert await declaration.run("weather?") == "It is 18C."

    envelopes = turn.envelopes()
    assert "TOOL_CALL_START" in types(envelopes)
    result = next(e["event"] for e in envelopes if e["event"]["type"] == "TOOL_CALL_RESULT")
    assert result["content"] == "18C in Lisbon"


async def test_a_run_that_asks_to_confirm_a_tool_call_fails() -> None:
    def book(airline: str) -> str:
        """Book a flight.

        Args:
            airline: the airline
        """
        raise AssertionError("a gated tool must not run")  # pragma: no cover

    call = {"tool_calls": [{"id": "c1", "type": "function", "name": "book", "arguments": '{"airline": "LOT"}'}]}
    agent = Agent(
        llm=FakeLLM([[call, USAGE], [{"response": "I need your OK."}, USAGE]]),
        prompt="Terse.",
        tools=[book],
        hooks=[create_confirmation_hook(tool_names=["book"])],
    )
    declaration = declare_subagent(agent, name="booker", description="Books.")

    with served_turn() as turn, pytest.raises(RuntimeError, match=r"asked to confirm a tool call \(book\)"):
        await declaration.run("book LOT")

    assert types(turn.envelopes())[-1] == "RUN_ERROR"


async def test_a_failed_model_call_fails_the_sub_run() -> None:
    class Down(FakeLLM):
        async def _call_streaming(self, prompt, options, tools=None, tool_choice=None):
            raise ConnectionError("model unreachable")

    declaration = declare_subagent(Agent(llm=Down([]), prompt="Terse."), name="flaky", description="F.")

    with served_turn() as turn, pytest.raises(ConnectionError):
        await declaration.run("x")

    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="flaky", terminal="RUN_ERROR")
    assert envelopes[-1]["event"]["message"] == "ConnectionError: model unreachable"


# --- as a tool of an orchestrating v1 agent ------------------------------------------------------


def test_as_a_tool_it_is_a_v1_tool_over_the_declared_contract() -> None:
    researcher = declare_subagent(Agent(llm=_says(), prompt="Terse."), name="researcher", description="Researches.")

    tool = subagent_tool(researcher)

    assert (tool.name, tool.description) == ("researcher", "Researches.")
    assert tool.parameters == researcher.input_model.model_json_schema()


async def test_as_a_tool_an_orchestrator_delegates_and_gets_the_output_back_as_json() -> None:
    researcher = declare_subagent(
        Agent(llm=_says(json.dumps({"headline": "x"})), prompt=ResearchPrompt),
        name="researcher",
        description="Researches.",
        input_type=Question,
    )
    orchestrator_llm = FakeLLM(
        [
            [
                {
                    "tool_calls": [
                        {"id": "call-5", "type": "function", "name": "researcher", "arguments": '{"question": "why"}'}
                    ]
                },
                USAGE,
            ],
            [{"response": "Done."}, USAGE],
        ]
    )
    orchestrator = Agent(llm=orchestrator_llm, prompt="Delegate.", tools=[subagent_tool(researcher)])

    with served_turn() as turn:
        answer = await _streamed(orchestrator, "plan")

    assert answer == "Done."
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["input"] == {"question": "why"}
    tool_message = next(m for m in orchestrator_llm.seen_prompts[-1] if m["role"] == "tool")
    assert json.loads(tool_message["content"]) == {"headline": "x", "sources": []}


async def test_as_a_tool_a_failed_run_is_a_failed_tool_call_not_a_failed_orchestrator_run() -> None:
    class Down(FakeLLM):
        async def _call_streaming(self, prompt, options, tools=None, tool_choice=None):
            raise ConnectionError("model unreachable")

    flaky = declare_subagent(Agent(llm=Down([]), prompt="Terse."), name="flaky", description="F.")
    orchestrator_llm = FakeLLM(
        [
            [{"tool_calls": [{"id": "c1", "type": "function", "name": "flaky", "arguments": '{"task": "x"}'}]}],
            [{"response": "Sorry."}, USAGE],
        ]
    )
    orchestrator = Agent(llm=orchestrator_llm, prompt="Delegate.", tools=[subagent_tool(flaky)])

    with served_turn() as turn:
        answer = await _streamed(orchestrator, "go")

    assert answer == "Sorry."
    tool_message = next(m for m in orchestrator_llm.seen_prompts[-1] if m["role"] == "tool")
    assert tool_message["content"] == "Tool flaky failed: ConnectionError"
    assert types(turn.envelopes())[-1] == "RUN_ERROR"
