"""Translate LangGraph messages/values streams without deriving memory from the wire log."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from rb2.adapter import (
    AgentRegistration,
    AgentRunner,
    ArtifactSink,
    FunctionAdapter,
    MemoryStamp,
    Rewritten,
    TurnContext,
    UserContext,
    attachment_parts,
    drain_artifacts,
    last_user_message,
    new_id,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    usage_by_model_from_calls,
    usage_event,
)

from langgraph.graph.state import CompiledStateGraph


def _load(memory: bytes | None) -> dict[str, Any]:
    state = json.loads(memory)[0] if memory else {"messages": []}
    state["messages"] = messages_from_dict(state["messages"])
    return state


def _dump(state: dict[str, Any]) -> bytes:
    # The journal folds JSON arrays; one entry carries the complete graph state.
    return json.dumps([{**state, "messages": messages_to_dict(state["messages"])}], allow_nan=False).encode()


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(
        p if isinstance(p, str) else p.get("text", "")
        for p in content
        if isinstance(p, str) or isinstance(p, dict) and p.get("type") == "text"
    )


@dataclass
class LangGraphFunctionAdapter(FunctionAdapter):
    """Serve a function yielding graph.astream(..., stream_mode=['messages', 'values']).

    agent_history is a state dict with native messages. Other state fields must be JSON values.
    The graph must have no checkpointer: ragbits commits state only after a completed turn.
    """

    framework = "langgraph"
    sdk: str = "langgraph"
    # stream() refuses any attachment, whatever the function does, so none is ever stored.
    attachment_kinds = frozenset()

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        state = _load(ctx.memory)
        seen = {m.id for m in state["messages"] if m.id}
        user = last_user_message(ctx.run_input)
        if user and attachment_parts(ctx.run_input):
            raise ValueError("The LangGraph adapter currently accepts text input only")
        started: set[str] = set()
        ended: set[str] = set()
        calls: set[str] = set()
        results: set[str] = set()
        billed: set[str] = set()
        final_state = None
        token = set_artifact_sink(ArtifactSink())
        try:
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            async with self.agent_stream(ctx, agent_history=state, user_input=user[1] if user else "") as native:
                async for item in native:
                    if isinstance(item, BaseEvent):
                        yield item
                        continue
                    mode, payload = item
                    if mode == "messages":
                        message, _metadata = payload
                        if not isinstance(message, AIMessageChunk) or message.id in seen:
                            continue
                        mid = message.id
                        if not mid:
                            raise ValueError("Streamed LangGraph messages must have ids")
                        text = _text(message.content)
                        if text:
                            if mid not in started:
                                started.add(mid)
                                yield TextMessageStartEvent(message_id=mid, role="assistant")
                            yield TextMessageContentEvent(message_id=mid, delta=text)
                    elif mode == "values":
                        if "__interrupt__" in payload:
                            raise ValueError("LangGraph interrupts require checkpoint resume and are not supported")
                        if "messages" not in payload:
                            raise ValueError("LangGraph state must contain a messages list")
                        final_state = payload
                        for message in payload["messages"]:
                            mid = message.id
                            if mid in seen:
                                continue
                            if isinstance(message, AIMessage):
                                if not mid:
                                    raise ValueError("LangGraph messages must have ids (use the add_messages reducer)")
                                text = _text(message.content)
                                if text and mid not in started:
                                    started.add(mid)
                                    yield TextMessageStartEvent(message_id=mid, role="assistant")
                                    yield TextMessageContentEvent(message_id=mid, delta=text)
                                if mid in started and mid not in ended:
                                    ended.add(mid)
                                    yield TextMessageEndEvent(message_id=mid)
                                for call in message.tool_calls:
                                    cid = call["id"]
                                    if cid in calls:
                                        continue
                                    calls.add(cid)
                                    yield ToolCallStartEvent(
                                        tool_call_id=cid, tool_call_name=call["name"], parent_message_id=mid
                                    )
                                    yield ToolCallArgsEvent(tool_call_id=cid, delta=json.dumps(call["args"]))
                                    yield ToolCallEndEvent(tool_call_id=cid)
                                if message.usage_metadata and mid not in billed:
                                    billed.add(mid)
                                    u = message.usage_metadata
                                    metadata = message.response_metadata
                                    ctx.llm_calls.append(
                                        {
                                            "model": metadata.get("model_name") or metadata.get("model"),
                                            "provider": metadata.get("model_provider"),
                                            "provider_response_id": mid,
                                            "input_tokens": u["input_tokens"],
                                            "output_tokens": u["output_tokens"],
                                            "raw": dict(u),
                                        }
                                    )
                            elif isinstance(message, ToolMessage) and message.tool_call_id not in results:
                                results.add(message.tool_call_id)
                                yield ToolCallResultEvent(
                                    message_id=mid or new_id(),
                                    tool_call_id=message.tool_call_id,
                                    content=_text(message.content),
                                    role="tool",
                                )
                    else:
                        raise ValueError(f"Unsupported LangGraph stream mode: {mode!r}; use messages and values")
            if final_state is None:
                raise ValueError("LangGraph stream produced no values; state cannot be persisted")
            memory = _dump(final_state)
            for mid in started - ended:
                yield TextMessageEndEvent(message_id=mid)
            ctx.usage = {
                "requests": len(ctx.llm_calls),
                "input_tokens": sum(call["input_tokens"] for call in ctx.llm_calls),
                "output_tokens": sum(call["output_tokens"] for call in ctx.llm_calls),
                "tool_calls": len(calls),
            }
            if ctx.llm_calls:
                ctx.model = ctx.llm_calls[-1]["model"]
                ctx.provider = ctx.llm_calls[-1]["provider"]
            yield usage_event(usage_by_model_from_calls(ctx.llm_calls))
            async for event in drain_artifacts(ctx):
                yield event
            yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            ctx.memory_outcome = Rewritten(
                full=memory, stamp=MemoryStamp(sdk="langgraph", version=sdk_version("langgraph"))
            )
        finally:
            reset_artifact_sink(token)


def _validate_graph(graph: CompiledStateGraph) -> None:
    if graph.checkpointer is not None and graph.checkpointer is not False:
        raise ValueError("Compile the graph without a checkpointer. Ragbits persists the completed state.")
    if "messages" not in graph.channels:
        raise ValueError("LangGraph state must have a messages field, for example MessagesState")


def _run_agent(graph: CompiledStateGraph, text: str, history: dict, _context: UserContext) -> AsyncIterator[Any]:
    state = dict(history)
    if text:
        state["messages"] = [*state["messages"], HumanMessage(content=text)]
    return graph.astream(state, stream_mode=["messages", "values"])


agent_runner = AgentRunner(CompiledStateGraph, _run_agent, validate=_validate_graph, attachment_kinds=frozenset())


def build_adapter(registration: AgentRegistration) -> LangGraphFunctionAdapter:
    return LangGraphFunctionAdapter(fn=registration.fn, sdk=registration.name)
