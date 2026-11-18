# LangGraph adapter

Install `rb2-adapters-langgraph` and register with `framework="langgraph"`.
The registered async generator receives the usual five arguments; `agent_history` is a
LangGraph state dictionary with native LangChain messages (initially `{"messages": []}`).
Yield the default tuple format from `astream` with both `messages` and `values` modes.

```python
import rb2
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from rb2.adapters.langgraph import build_context

builder = StateGraph(MessagesState)
builder.add_node("answer", lambda state: {"messages": [AIMessage(content="Hello!")]})
builder.add_edge(START, "answer")
builder.add_edge("answer", END)
graph = builder.compile()  # no checkpointer: ragbits owns persistence
app = rb2.create_app()


@app.agent(name="assistant", framework="langgraph")
async def assistant(user_input, agui_history, agent_history, user_context, settings):
    state = dict(agent_history)
    if user_input:
        prompt = "\n\n".join(filter(None, (build_context(), user_input)))
        state["messages"] = [*state["messages"], HumanMessage(content=prompt)]
    async for event in graph.astream(state, stream_mode=["messages", "values"]):
        yield event


if __name__ == "__main__":
    app.run()
```

Use `build_tools()` inside the served function to render the current turn's capability tools.
Bind the same tools to your chat model and `ToolNode`; build the graph per turn when its tool
set changes. `build_context()` renders capability context for your prompt. Forward LangGraph's
`config` to async model calls on Python 3.10 so token streaming callbacks propagate.

Ragbits translates assistant text, tool calls and tool results to AG-UI. Completed AI messages'
`usage_metadata` supplies token counts; model/provider names come from `response_metadata`.
Model calls omitted from state must be reported separately with `rb2.adapter.record_llm_calls`.
State is a complete checkpoint after a successful turn, with messages encoded using LangChain's
message dictionaries and other fields restricted to JSON values. Client transcript history is
never used to restore state. Errors and cancellation do not advance stored memory.

Use a `messages` field with the `add_messages` reducer (as in `MessagesState`) to assign stable
message IDs. Checkpointers, interrupt/resume, subgraph stream tuples, custom stream modes and
multimodal input are not supported. Do not attach a checkpointer: its writes would bypass ragbits's
atomic turn commit and cancellation policy. Graph execution and tool choice remain application-owned.
