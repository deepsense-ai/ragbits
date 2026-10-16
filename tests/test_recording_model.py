import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.test import TestModel
from rb2.adapters.pydantic import RecordingModel
from rb2.adapters.pydantic.runner import _compaction_llm_calls
from rb2.core.usage import bind_llm_call_sink, reset_llm_call_sink


async def test_recording_model_bills_each_request_with_its_purpose() -> None:
    seen: list[dict] = []
    token = bind_llm_call_sink(seen.extend)
    try:
        agent = Agent(RecordingModel(TestModel(custom_output_text="hi"), purpose="title"))
        await agent.run("x")
    finally:
        reset_llm_call_sink(token)
    assert [(r["purpose"], r["agent_id"]) for r in seen] == [("title", None)]
    assert seen[0]["duration_ms"] >= 0 and seen[0]["at"]


async def test_recording_model_bills_streamed_requests() -> None:
    seen: list[dict] = []
    token = bind_llm_call_sink(seen.extend)
    try:
        agent = Agent(RecordingModel(TestModel(custom_output_text="hi"), purpose="subagent", agent_id="hubspot"))
        async with agent.run_stream("x") as run:
            await run.get_output()
    finally:
        reset_llm_call_sink(token)
    assert [(r["purpose"], r["agent_id"]) for r in seen] == [("subagent", "hubspot")]


async def test_recording_model_outside_a_turn_still_answers() -> None:
    result = await Agent(RecordingModel(TestModel(custom_output_text="hi"), purpose="title")).run("x")
    assert result.output == "hi"


def test_compaction_rows_carry_purpose() -> None:
    rows = _compaction_llm_calls([ModelResponse(parts=[TextPart("s")], model_name="m")])
    assert rows[0]["purpose"] == "compaction" and rows[0]["agent_id"] == "compaction"


async def test_recording_model_bills_a_stream_whose_body_raises() -> None:
    seen: list[dict] = []
    token = bind_llm_call_sink(seen.extend)
    try:
        agent = Agent(RecordingModel(TestModel(custom_output_text="hi"), purpose="subagent"))
        with pytest.raises(RuntimeError, match="client gone"):
            async with agent.run_stream("x") as run:
                await run.get_output()
                raise RuntimeError("client gone")
    finally:
        reset_llm_call_sink(token)
    assert [r["purpose"] for r in seen] == ["subagent"]
