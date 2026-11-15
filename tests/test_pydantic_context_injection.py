"""``RagbitsTools(context=True)`` hands the model the turn's context blocks (ADR 0282).

Off by default: an agent function splices ``build_context()`` itself (ADR 0038). On, ``system``
blocks join the agent's instructions and ``turn`` blocks ride ahead of the user's message in the
run's first request. Driven with ``FunctionModel`` so the test reads exactly what the model got.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ImageUrl,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from rb2.adapters.pydantic import RagbitsTools
from rb2.core.capability import Capability, ContextBlock, reset_turn_capabilities, set_turn_capabilities

SYSTEM = ContextBlock(kind="test.system", data="Maya manages the Krakow office", render=lambda d: f"<memo>{d}</memo>")
TURN = ContextBlock(kind="test.turn", data="refunds", render=lambda d: f"<labels>{d}</labels>", placement="turn")


class Recorder:
    """A model that records each request — its instructions and user prompts — then answers."""

    def __init__(self, tool_first: bool = False) -> None:
        self.requests: list[tuple[str | None, list[Any]]] = []
        self._tool_first = tool_first

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts = [
            p.content for m in messages if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, UserPromptPart)
        ]
        self.requests.append((info.instructions, prompts))
        if self._tool_first and len(self.requests) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="ping", args={})])
        return ModelResponse(parts=[TextPart("ok")])


@pytest.fixture
def turn() -> Iterator[None]:
    token = set_turn_capabilities(Capability(context=[SYSTEM, TURN]))
    try:
        yield
    finally:
        reset_turn_capabilities(token)


def _agent(recorder: Recorder, **ragbits: Any) -> Agent:
    agent = Agent(FunctionModel(recorder), instructions="BASE", capabilities=[RagbitsTools(**ragbits)])

    @agent.tool_plain
    def ping() -> str:
        return "pong"

    return agent


async def test_off_by_default_the_model_gets_no_block(turn: None) -> None:
    recorder = Recorder()
    await _agent(recorder).run("hi")
    assert recorder.requests == [("BASE", ["hi"])]


async def test_on_system_blocks_join_the_instructions_and_turn_blocks_ride_ahead(turn: None) -> None:
    recorder = Recorder()
    result = await _agent(recorder, context=True).run("hi")

    assert recorder.requests == [
        ("BASE\n\n<memo>Maya manages the Krakow office</memo>", ["<labels>refunds</labels>\n\nhi"])
    ]
    # The message is kept as it was sent, like the Claude adapter's transcript.
    stored = [
        p.content
        for m in result.new_messages()
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart)
    ]
    assert stored == ["<labels>refunds</labels>\n\nhi"]


async def test_a_request_after_a_tool_call_does_not_add_the_turn_blocks_again(turn: None) -> None:
    recorder = Recorder(tool_first=True)
    await _agent(recorder, context=True).run("hi")

    assert len(recorder.requests) == 2
    assert recorder.requests[1][1] == ["<labels>refunds</labels>\n\nhi"]
    assert all("<memo>" in (instructions or "") for instructions, _ in recorder.requests)


async def test_only_the_new_message_gets_the_turn_blocks(turn: None) -> None:
    first = await Agent(FunctionModel(Recorder())).run("earlier")
    recorder = Recorder()
    await _agent(recorder, context=True).run("hi", message_history=first.all_messages())
    assert recorder.requests[0][1] == ["earlier", "<labels>refunds</labels>\n\nhi"]


async def test_a_multimodal_message_gets_the_blocks_as_its_first_item(turn: None) -> None:
    recorder = Recorder()
    image = ImageUrl(url="https://example.com/receipt.png")
    await _agent(recorder, context=True).run(["what is this?", image])
    assert recorder.requests[0][1] == [["<labels>refunds</labels>", "what is this?", image]]


async def test_outside_a_turn_there_is_nothing_to_add() -> None:
    recorder = Recorder()
    await _agent(recorder, context=True).run("hi")
    assert recorder.requests == [("BASE", ["hi"])]
