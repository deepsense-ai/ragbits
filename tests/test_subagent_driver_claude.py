"""The Claude Agent SDK sub-agent driver and ``subagent_tool`` (ADR 0245), on a fake ``query``.

The SDK has no offline model: a run is a CLI subprocess behind ``query()``. So ``query`` is replaced
with a scripted message stream, and everything the driver does around it — the options it runs
with, ``ClaudeAguiMapper``, the ``ResultMessage`` it reads its output and model calls from, closing
the stream — is the adapter's own code. Which call delegated (``parentToolCallId``) is not asserted
here: how the Claude tool learns it is changing separately.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage
from claude_agent_sdk.types import StreamEvent
from pydantic import BaseModel
from rb2.adapters.claude import subagents as claude_subagents
from rb2.adapters.claude.subagents import ClaudeSubagent, ClaudeSubagentDriver, subagent_driver, subagent_tool
from rb2.core.subagents import declare_subagent, driver_for
from rb2.core.tool_declaration import UNSPECIFIED
from subagent_helpers import assert_one_whole_run, served_turn, types


class Findings(BaseModel):
    headline: str
    sources: list[str] = []


def _streamed_text(text: str, *, message_id: str = "msg_1", model: str = "claude-test-1") -> list[StreamEvent]:
    def event(payload: dict) -> StreamEvent:
        return StreamEvent(uuid="u", session_id="s", event=payload)

    return [
        event({"type": "message_start", "message": {"id": message_id, "model": model}}),
        event({"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}),
        event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        event({"type": "content_block_stop", "index": 0}),
    ]


def _result(**fields: Any) -> ResultMessage:
    defaults: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 10,
        "duration_api_ms": 8,
        "is_error": False,
        "num_turns": 1,
        "session_id": "s",
        "model_usage": {"claude-test-1": {"inputTokens": 12, "outputTokens": 4}},
    }
    return ResultMessage(**{**defaults, **fields})


class FakeQuery:
    """Stands in for ``claude_agent_sdk.query``: records each call, replays ``messages``."""

    def __init__(self, messages: list[Any], *, stall: bool = False) -> None:
        self.messages = messages
        self.stall = stall
        self.calls: list[tuple[str, ClaudeAgentOptions]] = []
        self.closed = 0
        self.streaming = asyncio.Event()

    def __call__(self, *, prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[Any]:
        self.calls.append((prompt, options))
        return self._messages()

    async def _messages(self) -> AsyncIterator[Any]:
        try:
            for message in self.messages:
                yield message
            self.streaming.set()
            if self.stall:
                await asyncio.sleep(30)
        finally:
            self.closed += 1


@pytest.fixture
def fake_query(monkeypatch):
    def install(messages: list[Any], **options: Any) -> FakeQuery:
        fake = FakeQuery(messages, **options)
        monkeypatch.setattr(claude_subagents, "query", fake)
        return fake

    return install


# --- what it runs -------------------------------------------------------------------------------


def test_it_runs_a_claude_subagent_or_bare_options_and_nothing_else() -> None:
    assert subagent_driver.accepts(ClaudeSubagent(ClaudeAgentOptions()))
    assert subagent_driver.accepts(ClaudeAgentOptions())
    assert not subagent_driver.accepts(object())
    assert isinstance(driver_for(ClaudeSubagent()), ClaudeSubagentDriver)
    assert declare_subagent(ClaudeAgentOptions(), name="c", description="C.").framework == "claude_agent"


def test_its_output_type_is_the_declared_one_text_or_unspecified_for_the_options_own_schema() -> None:
    assert subagent_driver.output_type(ClaudeSubagent(output_type=Findings)) is Findings
    assert subagent_driver.output_type(ClaudeAgentOptions()) is str
    own_schema = ClaudeAgentOptions(output_format={"type": "json_schema", "schema": {"type": "object"}})
    assert subagent_driver.output_type(own_schema) is UNSPECIFIED
    assert declare_subagent(own_schema, name="c", description="C.").output_schema is None


# --- a run --------------------------------------------------------------------------------------


async def test_a_typed_run_asks_for_its_schema_and_validates_the_structured_output(fake_query) -> None:
    fake = fake_query(
        [*_streamed_text("Looking."), _result(structured_output={"headline": "Late spring", "sources": ["ipma"]})]
    )
    options = ClaudeAgentOptions(model="claude-test-1", system_prompt="Research.")
    declaration = declare_subagent(
        ClaudeSubagent(options, output_type=Findings), name="researcher", description="Researches."
    )

    with served_turn() as turn:
        output = await declaration.run("Lisbon")

    assert output == Findings(headline="Late spring", sources=["ipma"])
    [(prompt, ran_with)] = fake.calls
    assert prompt == "Lisbon"
    assert ran_with.output_format == {"type": "json_schema", "schema": Findings.model_json_schema()}
    assert ran_with.include_partial_messages is True
    assert ran_with.setting_sources == []
    assert (ran_with.model, ran_with.system_prompt) == ("claude-test-1", "Research.")
    # the declared options are left as they were
    assert options.output_format is None and options.include_partial_messages is False
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["framework"] == "claude_agent"
    assert types(envelopes)[1:-1] == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]
    assert envelopes[-1]["event"]["result"] == {"headline": "Late spring", "sources": ["ipma"]}
    [row] = turn.billed
    assert (row["purpose"], row["agent_id"], row["model"], row["input_tokens"], row["output_tokens"]) == (
        "subagent",
        "researcher",
        "claude-test-1",
        12,
        4,
    )
    assert fake.closed == 1


async def test_setting_sources_the_application_chose_are_kept(fake_query) -> None:
    fake = fake_query([_result(result="ok")])

    await declare_subagent(ClaudeAgentOptions(setting_sources=["project"]), name="c", description="C.").run("x")

    assert fake.calls[0][1].setting_sources == ["project"]


async def test_a_text_run_answers_with_the_final_text(fake_query) -> None:
    fake_query([*_streamed_text("late spring"), _result(result="late spring")])

    with served_turn() as turn:
        output = await declare_subagent(ClaudeAgentOptions(), name="writer", description="W.").run("when?")

    assert output == "late spring"
    assert turn.envelopes()[-1]["event"]["result"] == "late spring"


async def test_bare_options_with_their_own_schema_answer_with_its_json_untyped(fake_query) -> None:
    fake = fake_query([_result(structured_output={"anything": [1, 2]})])
    schema = {"type": "json_schema", "schema": {"type": "object"}}

    output = await declare_subagent(ClaudeAgentOptions(output_format=schema), name="c", description="C.").run("x")

    assert output == {"anything": [1, 2]}
    assert fake.calls[0][1].output_format == schema


@pytest.mark.parametrize(
    "messages, error",
    [
        ([*_streamed_text("hm")], "produced no ResultMessage"),
        (
            [_result(is_error=True, subtype="error_during_execution", errors=["rate limited"])],
            "the Claude run failed (error_during_execution: rate limited)",
        ),
        ([_result(result="no json")], "returned no structured output"),
    ],
)
async def test_a_run_without_a_usable_result_fails_the_sub_run(fake_query, messages, error) -> None:
    fake = fake_query(messages)
    declaration = declare_subagent(ClaudeSubagent(output_type=Findings), name="flaky", description="F.")

    with served_turn() as turn, pytest.raises(RuntimeError, match=error.replace("(", r"\(").replace(")", r"\)")):
        await declaration.run("x")

    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="flaky", terminal="RUN_ERROR")
    assert error in envelopes[-1]["event"]["message"]
    assert turn.billed == []
    assert fake.closed == 1


async def test_a_cancelled_run_closes_the_sdks_generator(fake_query) -> None:
    fake = fake_query([*_streamed_text("working")], stall=True)
    declaration = declare_subagent(ClaudeAgentOptions(), name="slow", description="S.")

    with served_turn():
        task = asyncio.create_task(declaration.run("x"))
        await asyncio.wait_for(fake.streaming.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert fake.closed == 1


# --- as a tool ----------------------------------------------------------------------------------


async def test_as_a_tool_it_is_an_mcp_tool_over_the_declared_contract_answering_with_json(fake_query) -> None:
    fake_query([_result(structured_output={"headline": "x"})])
    researcher = declare_subagent(
        ClaudeSubagent(output_type=Findings), name="researcher", description="Researches one question."
    )

    tool = subagent_tool(researcher)

    assert (tool.name, tool.description) == ("researcher", "Researches one question.")
    assert tool.input_schema == researcher.input_model.model_json_schema()
    with served_turn() as turn:
        answer = await tool.handler({"task": "dig"})

    assert "is_error" not in answer
    assert answer["content"] == [{"type": "text", "text": '{"headline": "x", "sources": []}'}]
    envelopes = turn.envelopes()
    assert_one_whole_run(envelopes, name="researcher")
    assert envelopes[0]["input"] == {"task": "dig"}


async def test_as_a_tool_a_failed_run_is_an_is_error_result_not_a_failed_turn(fake_query) -> None:
    fake_query([_result(is_error=True, subtype="error_max_turns")])
    tool = subagent_tool(declare_subagent(ClaudeAgentOptions(), name="flaky", description="F."))

    with served_turn() as turn:
        answer = await tool.handler({"task": "x"})

    assert answer == {"content": [{"type": "text", "text": "Tool flaky failed: RuntimeError"}], "is_error": True}
    assert types(turn.envelopes())[-1] == "RUN_ERROR"


async def test_as_a_tool_invalid_arguments_never_start_a_run(fake_query) -> None:
    fake = fake_query([_result(result="never")])
    tool = subagent_tool(declare_subagent(ClaudeAgentOptions(), name="c", description="C."))

    with served_turn() as turn:
        answer = await tool.handler({"task": "x", "smuggled": 1})

    assert answer["is_error"] is True
    assert fake.calls == [] and turn.envelopes() == []
