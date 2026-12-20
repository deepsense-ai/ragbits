"""LangGraph integration with real graphs and deterministic model messages."""

import asyncio
import json
from importlib.metadata import entry_points

import pytest
from ag_ui.core import RunAgentInput, UserMessage
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from rb2.adapter import AgentRegistration, TurnContext
from rb2.adapters.langgraph import LangGraphFunctionAdapter, build_adapter, render_tool


def context(memory=None):
    return TurnContext(
        tenant_id="tenant",
        conversation_id="conversation",
        memory=memory,
        run_input=RunAgentInput(
            thread_id="conversation",
            run_id="run",
            state={},
            tools=[],
            context=[],
            forwarded_props={},
            messages=[UserMessage(id="user", content="hello")],
        ),
    )


def test_discovery():
    module = next(ep for ep in entry_points(group="rb2.adapters") if ep.name == "langgraph").load()
    assert module.build_adapter is build_adapter


async def test_graph_state_roundtrip_and_usage():
    class State(MessagesState):
        count: int

    def answer(state):
        return {
            "count": state.get("count", 0) + 1,
            "messages": [
                AIMessage(
                    content="response",
                    usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
                    response_metadata={"model_name": "test", "model_provider": "test"},
                )
            ],
        }

    builder = StateGraph(State)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    graph = builder.compile()
    received = []

    async def agent(user_input, agent_history, **kwargs):
        received.append(agent_history)
        state = {**agent_history, "messages": [*agent_history["messages"], HumanMessage(content=user_input)]}
        async for item in graph.astream(state, stream_mode=["messages", "values"]):
            yield item

    adapter = build_adapter(AgentRegistration(name="test", framework="langgraph", fn=agent))
    first = context()
    events = [event async for event in adapter.stream(first)]
    assert [e.delta for e in events if e.type == "TEXT_MESSAGE_CONTENT"] == ["response"]
    assert len(first.llm_calls) == 1
    from rb2.history.memory_journal import fold_chunks

    second = context(fold_chunks([first.memory_outcome.full]))
    events = [event async for event in adapter.stream(second)]
    assert [e.delta for e in events if e.type == "TEXT_MESSAGE_CONTENT"] == ["response"]
    assert len(received[1]["messages"]) == 2
    assert isinstance(received[1]["messages"][0], HumanMessage)
    assert json.loads(second.memory_outcome.full)[0]["count"] == 2
    assert len(second.llm_calls) == 1


async def test_streaming_text_and_tool_lifecycle():
    async def agent(**kwargs):
        yield "messages", (AIMessageChunk(id="a", content="hel"), {})
        yield "messages", (AIMessageChunk(id="a", content="lo"), {})
        ai = AIMessage(id="a", content="hello", tool_calls=[{"id": "call", "name": "lookup", "args": {"x": 1}}])
        yield "values", {"messages": [ai]}
        yield "values", {"messages": [ai, ToolMessage(id="t", content="found", tool_call_id="call")]}

    events = [e async for e in LangGraphFunctionAdapter(agent).stream(context())]
    assert [e.delta for e in events if e.type == "TEXT_MESSAGE_CONTENT"] == ["hel", "lo"]
    assert [e.type for e in events if e.type.startswith("TOOL")] == [
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TOOL_CALL_RESULT",
    ]
    assert sum(e.type == "TEXT_MESSAGE_END" for e in events) == 1


@pytest.mark.parametrize("failure", ["error", "missing", "interrupt", "json"])
async def test_failures_do_not_advance_memory(failure):
    async def agent(**kwargs):
        if failure == "error":
            yield "values", {"messages": []}
            raise RuntimeError("failed")
        if failure == "interrupt":
            yield "values", {"messages": [], "__interrupt__": ["pause"]}
        if failure == "json":
            yield "values", {"messages": [], "unsupported": object()}
        if False:
            yield

    ctx = context()
    with pytest.raises((ValueError, RuntimeError, TypeError)):
        _ = [e async for e in LangGraphFunctionAdapter(agent).stream(ctx)]
    assert ctx.memory_outcome is None


async def test_cancel_closes_producer_and_does_not_commit():
    waiting = asyncio.Event()
    closed = asyncio.Event()

    async def agent(**kwargs):
        try:
            yield "values", {"messages": []}
            waiting.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    ctx = context()

    async def consume():
        return [e async for e in LangGraphFunctionAdapter(agent).stream(ctx)]

    task = asyncio.create_task(consume())
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert ctx.memory_outcome is None


async def test_capability_tool_schema_handler_and_call_scope():
    from rb2 import current_tool_call_id
    from rb2.adapter import ToolSpec

    async def handler(value):
        assert current_tool_call_id() == "call"
        return value * 2

    spec = ToolSpec(
        name="test__double",
        method_name="double",
        description="Double",
        parameters={"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]},
        handler=handler,
    )
    tool = render_tool(spec)
    result = await tool.ainvoke({"type": "tool_call", "id": "call", "name": spec.name, "args": {"value": 3}})
    assert result.content == "6"
    assert tool.args_schema == spec.parameters


def test_served_turn_restores_committed_graph_state(db_conn, tenant, monkeypatch):
    from fastapi.testclient import TestClient
    from rb2.serve.app import build_fastapi_app

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    received = []

    async def agent(agent_history, user_input, **kwargs):
        received.append(agent_history)
        count = agent_history.get("count", 0) + 1
        yield (
            "values",
            {
                "messages": [
                    *agent_history["messages"],
                    HumanMessage(id=f"u{count}", content=user_input),
                    AIMessage(id=f"a{count}", content="ok"),
                ],
                "count": count,
            },
        )

    app = build_fastapi_app(adapters={"graph": LangGraphFunctionAdapter(agent, sdk="graph")}, db=db_conn)
    with TestClient(app) as client:
        for run in (1, 2):
            payload = context().run_input.model_dump(by_alias=True)
            payload["runId"] = f"run-{run}"
            payload["forwardedProps"] = {"agent": "graph"}
            response = client.post("/agui", json=payload)
            assert response.status_code == 200
            assert '"type":"RUN_FINISHED"' in response.text
            assert "RUN_ERROR" not in response.text
    assert received[1]["count"] == 1
    assert len(received[1]["messages"]) == 2


async def test_text_parts_are_text_input():
    seen = []

    async def agent(user_input, **kwargs):
        seen.append(user_input)
        yield "values", {"messages": [AIMessage(id="a", content="ok")]}

    ctx = context()
    ctx.run_input.messages = [UserMessage(id="u", content=[{"type": "text", "text": "hello"}])]
    events = [event async for event in LangGraphFunctionAdapter(agent).stream(ctx)]
    assert events[-1].type == "RUN_FINISHED"
    assert seen == ["hello"]
