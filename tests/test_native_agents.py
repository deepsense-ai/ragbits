"""Serve SDK objects and per-turn factories through the same path as decorated handlers."""

import asyncio
import json

import pytest
import rb2
from ag_ui.core import RunAgentInput, UserMessage
from memory_helpers import memory_full
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from rb2.adapter import TurnContext
from rb2.core.registration import build_adapters_for


def _echo(user_input):
    from rb2.adapters.pydantic import stream_run

    return stream_run(Agent(TestModel(custom_output_text=f"echo {user_input}")).run_stream_events(user_input))


async def _not_a_stream(user_input):
    return user_input


def _turn(text, *, channel="web", memory=None, conversation="chat"):
    return TurnContext(
        tenant_id="test",
        conversation_id=conversation,
        channel_id=channel,
        memory=memory,
        run_input=RunAgentInput(
            thread_id=conversation,
            run_id=text,
            messages=[UserMessage(id=text, content=text)],
            tools=[],
            context=[],
            state={},
            forwarded_props={},
        ),
    )


async def _reply(adapter, ctx):
    events = [event async for event in adapter.stream(ctx)]
    assert events[0].type == "RUN_STARTED" and events[-1].type == "RUN_FINISHED"
    assert memory_full(ctx)
    return "".join(event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT")


async def test_native_agent_and_channel_function_share_the_same_conversation():
    app = rb2.create_app()
    agent = Agent(TestModel(custom_output_text="first"))
    assert app.add_agent(agent, name="help-desk", extensions=["files"], rest="skip") is app

    @app.agent(name="help-desk", channel="slack")
    def handle_slack(user_input, agent_history):
        from rb2.adapters.pydantic import stream_run

        assert agent_history[0].parts[0].content == "hello"
        assert agent_history[1].parts[0].content == "first"
        return stream_run(
            Agent(TestModel(custom_output_text="second")).run_stream_events(user_input, message_history=agent_history)
        )

    registration = app.agents()["help-desk"]
    assert registration.framework == "pydantic_ai"
    assert registration.for_channel("slack").roster == registration.roster
    adapter = build_adapters_for(app.agents())["help-desk"]
    assert adapter.sdk == "help-desk"
    first = _turn("hello")
    assert await _reply(adapter, first) == "first"
    assert first.usage["output_tokens"] > 0
    second = _turn("again", channel="slack", memory=memory_full(first))
    assert await _reply(adapter, second) == "second"
    assert len(json.loads(memory_full(second))) == 4


async def test_factory_is_lazy_and_creates_one_agent_per_concurrent_turn():
    built = []

    def create():
        agent = Agent(TestModel(custom_output_text=f"answer {len(built)}"))
        built.append(agent)
        return agent

    app = rb2.create_app().add_agent(factory=create, name="support")
    app.inspect_features()
    adapter = build_adapters_for(app.agents())["support"]
    assert built == []
    turns = [_turn(text, conversation=text) for text in ("one", "two")]
    replies = await asyncio.gather(*(_reply(adapter, ctx) for ctx in turns))
    assert sorted(replies) == ["answer 0", "answer 1"]
    assert len(built) == 2
    for ctx, reply in zip(turns, replies):
        history = json.loads(memory_full(ctx))
        assert history[0]["parts"][0]["content"] == ctx.conversation_id
        assert history[1]["parts"][0]["content"] == reply


async def test_factory_receives_declared_turn_inputs_fresh_each_turn():
    seen = []

    def by_keyword(*, settings, user_context):
        seen.append((user_context.conversation_id, settings))
        return Agent(TestModel(custom_output_text=settings.get("reply", "default")))

    def by_kwargs(**inputs):
        seen.append(sorted(inputs))
        return Agent(TestModel(custom_output_text="kwargs"))

    def only_context(user_context):
        seen.append(user_context.conversation_id)
        return Agent(TestModel(custom_output_text="context"))

    app = rb2.create_app().add_agent(factory=by_keyword, name="tuned")
    app.add_agent(factory=by_kwargs, name="open")
    app.add_agent(factory=only_context, name="narrow")
    app.inspect_features()
    assert seen == []
    adapters = build_adapters_for(app.agents())
    first = _turn("one", conversation="a")
    first.extras["settings"] = {"values": {"reply": "tuned"}}
    assert await _reply(adapters["tuned"], first) == "tuned"
    assert await _reply(adapters["tuned"], _turn("two", conversation="b")) == "default"
    assert await _reply(adapters["open"], _turn("three")) == "kwargs"
    assert await _reply(adapters["narrow"], _turn("four", conversation="c")) == "context"
    assert seen == [("a", {"reply": "tuned"}), ("b", {}), ["settings", "user_context"], "c"]


@pytest.mark.parametrize(
    "factory",
    [
        lambda user_input: None,
        lambda user_context, extra: None,
        lambda user_context, /: None,
        lambda *, agent_history: None,
    ],
)
def test_factory_rejects_undeclarable_inputs(factory):
    app = rb2.create_app()
    with pytest.raises(TypeError, match="support.*factory.*user_context, settings"):
        app.add_agent(factory=factory, name="support")
    assert app.agents() == {}


def test_factory_sees_only_admitted_turn_context(db_conn, tenant, monkeypatch):
    from fastapi.testclient import TestClient

    from tests.test_serve_api import _run_payload, _sse_events, _upload_payload

    seen = []

    def build():
        seen.append(rb2.current_context())
        return Agent("test")

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    app = rb2.create_app().add_agent(factory=build, name="stub")
    with TestClient(app.fastapi(extensions={}, db=db_conn)) as client:
        rejected = client.post("/agui", json=_upload_payload("blocked", "look", b"test"))
        assert _sse_events(rejected.text)[0]["code"] == "uploads_disabled"
        assert seen == []
        reply = client.post("/agui", json=_run_payload("allowed", "hi"))
        assert _sse_events(reply.text)[-1]["type"] == "RUN_FINISHED"
    (ctx,) = seen
    assert (ctx.tenant_id, ctx.user_id, ctx.conversation_id) == (tenant, "alice", "allowed")
    assert rb2.current_context() is None


async def test_openai_factory_and_native_channel_restore_sdk_items(monkeypatch):
    from agents import Agent as OpenAIAgent
    from agents import RunConfig, Runner
    from agents.testing import ModelStep, ScriptedModel, assistant_message

    # Keep tracing disabled only for these offline runs.
    run = Runner.run_streamed
    monkeypatch.setattr(Runner, "run_streamed", lambda *args: run(*args, run_config=RunConfig(tracing_disabled=True)))
    models = [ScriptedModel([ModelStep(output=[assistant_message(text)])]) for text in ("one", "two")]

    def build():
        return OpenAIAgent(name="Internal SDK name", model=models[0])

    app = rb2.create_app().add_agent(factory=build, name="support", framework="openai_agents")
    app.add_agent(OpenAIAgent(name="Mobile", model=models[1]), name="support", channel="mobile")
    adapter = build_adapters_for(app.agents())["support"]
    first = _turn("a")
    first.run_input.messages[0] = UserMessage(
        id="a",
        content=[
            {"type": "text", "text": "a"},
            {"type": "image", "source": {"type": "data", "value": "YWJj", "mimeType": "image/png"}},
        ],
    )
    assert await _reply(adapter, first) == "one"
    second = _turn("b", channel="mobile", memory=memory_full(first))
    assert await _reply(adapter, second) == "two"
    items = json.loads(memory_full(second))
    assert [item["role"] for item in items] == ["user", "assistant"] * 2
    assert items[0]["content"] == [
        {"type": "input_text", "text": "a"},
        {"type": "input_image", "image_url": "data:image/png;base64,YWJj"},
    ]
    assert items[2]["content"] == "b"


async def test_langgraph_preserves_custom_state_and_appends_only_the_new_message():
    from langchain_core.messages import AIMessage
    from langgraph.graph import END, START, MessagesState, StateGraph

    class State(MessagesState):
        count: int

    def respond(state):
        count = state.get("count", 0) + 1
        return {"messages": [AIMessage(content=f"reply {count}")], "count": count}

    builder = StateGraph(State)
    builder.add_node("respond", respond)
    builder.add_edge(START, "respond")
    builder.add_edge("respond", END)
    app = rb2.create_app()
    with pytest.raises(ValueError, match="checkpointer"):
        app.add_agent(builder.compile(checkpointer=True), name="support", framework="langgraph")
    app.add_agent(builder.compile(), name="support", framework="langgraph")
    adapter = build_adapters_for(app.agents())["support"]
    first = _turn("hello")
    assert await _reply(adapter, first) == "reply 1"
    second = _turn("again", memory=memory_full(first))
    second.run_input.messages.insert(0, UserMessage(id="old", content="display only"))
    assert await _reply(adapter, second) == "reply 2"
    (state,) = json.loads(memory_full(second))
    assert [m["data"]["content"] for m in state["messages"]] == ["hello", "reply 1", "again", "reply 2"]


async def test_v1_requires_a_factory_and_injects_history_only_into_fresh_agents():
    from ragbits.agents import Agent as LegacyAgent

    from tests.test_ragbits_real_agent import USAGE, FakeLLM

    llm = FakeLLM([[{"response": "Hi."}, USAGE], [{"response": "Done."}, USAGE]])
    built = []

    def build():
        agent = LegacyAgent(llm=llm, prompt="Be brief.")
        built.append(agent)
        return agent

    app = rb2.create_app()
    with pytest.raises(TypeError, match="factory"):
        app.add_agent(LegacyAgent(llm=llm, prompt="Be brief."), name="support", framework="ragbits")
    with pytest.raises(TypeError, match="ragbits.*factory"):
        app.add_agent(LegacyAgent(llm=llm, prompt="Be brief."), name="support")
    app.add_agent(factory=build, name="support", framework="ragbits")
    adapter = build_adapters_for(app.agents())["support"]
    assert built == [] and adapter.single_use_resumes
    first = _turn("hello")
    assert await _reply(adapter, first) == "Hi."
    second = _turn("again", memory=memory_full(first))
    assert await _reply(adapter, second) == "Done."
    assert len(built) == 2 and built[0] is not built[1]
    assert [item["content"] for item in llm.seen_prompts[1]] == ["Be brief.", "hello", "Hi.", "again"]


@pytest.mark.parametrize(
    ("options", "error", "match"),
    [
        ({}, TypeError, "agent.*factory"),
        ({"agent": object(), "factory": lambda: None}, TypeError, "agent.*factory"),
        ({"factory": 1}, TypeError, "factory"),
        ({"factory": lambda required: None}, TypeError, "factory"),
        ({"factory": asyncio.sleep}, TypeError, "factory"),
        ({"agent": "text"}, TypeError, "support.*pydantic_ai"),
        ({"agent": object(), "framework": "ragbits"}, TypeError, "factory"),
        ({"agent": object(), "framework": "pi"}, ValueError, "add_adapter"),
        ({"agent": object(), "framework": "not_installed"}, ImportError, "support.*not_installed"),
        ({"agent": object(), "framework": ""}, ValueError, "framework"),
        ({"agent": object(), "handler": _echo}, TypeError, "exactly one.*agent and handler="),
        ({"factory": lambda: None, "handler": _echo}, TypeError, "exactly one.*factory= and handler="),
        ({"agent": object(), "factory": lambda: None, "handler": _echo}, TypeError, "exactly one"),
        ({"handler": _not_a_stream}, TypeError, "support.*async iterator"),
        ({"handler": _echo, "framework": ""}, ValueError, "framework"),
    ],
)
def test_invalid_native_declaration_does_not_mutate_the_registry(options, error, match):
    app = rb2.create_app()
    with pytest.raises(error, match=match):
        app.add_agent(name="support", **options)
    assert app.agents() == {}


def test_native_channel_rejects_mismatches_before_changing_the_default():
    app = rb2.create_app()
    agent = Agent("test")
    app.add_agent(agent, name="support")
    original = app.agents()
    with pytest.raises(ValueError, match="already registered"):
        app.add_agent(agent, name="support")
    with pytest.raises(ValueError, match="framework"):
        app.add_agent(agent, name="support", channel="slack", framework="openai_agents")
    with pytest.raises(ValueError, match="extensions"):
        app.add_agent(agent, name="support", channel="slack", extensions=[])
    assert app.agents() == original
    app.add_agent(agent, name="support", channel="slack")
    with pytest.raises(ValueError, match="already"):
        app.add_agent(agent, name="support", channel="slack")


async def test_invalid_factory_result_names_the_agent_and_does_not_persist():
    app = rb2.create_app().add_agent(factory=lambda: asyncio.sleep(0), name="support")
    adapter = build_adapters_for(app.agents())["support"]
    ctx = _turn("a")
    with pytest.raises(TypeError, match="support.*factory.*coroutine"):
        await _reply(adapter, ctx)
    assert ctx.memory_outcome is None


async def test_add_agent_handler_matches_the_agent_decorator():
    via_add = rb2.create_app()
    assert via_add.add_agent(handler=_echo, name="echo", extensions=["files"], rest="skip") is via_add
    via_decorator = rb2.create_app().agent(handler=_echo, name="echo", extensions=["files"], rest="skip")

    added, decorated = via_add.agents()["echo"], via_decorator.agents()["echo"]
    assert added.framework == decorated.framework == "pydantic_ai"
    assert added.roster == decorated.roster
    adapter = build_adapters_for(via_add.agents())["echo"]
    assert await _reply(adapter, _turn("hi")) == "echo hi"


async def test_add_agent_handler_serves_a_channel_of_a_native_agent():
    app = rb2.create_app()
    app.add_agent(Agent(TestModel(custom_output_text="web")), name="support")
    assert app.add_agent(handler=_echo, name="support", channel="slack") is app
    with pytest.raises(ValueError, match="already"):
        app.add_agent(handler=_echo, name="support", channel="slack")

    adapter = build_adapters_for(app.agents())["support"]
    assert await _reply(adapter, _turn("hi")) == "web"
    assert await _reply(adapter, _turn("hi", channel="slack", conversation="other")) == "echo hi"


def test_add_agent_handler_channel_needs_a_default_and_keeps_its_framework():
    app = rb2.create_app()
    with pytest.raises(ValueError, match="no handler"):
        app.add_agent(handler=_echo, name="support", channel="slack")
    app.add_agent(handler=_echo, name="support")
    with pytest.raises(ValueError, match="framework"):
        app.add_agent(handler=_echo, name="support", channel="slack", framework="openai_agents")
    assert app.agents()["support"].channel_handlers == {}


def test_shared_sdk_objects_infer_their_framework():
    from agents import Agent as OpenAIAgent
    from langgraph.graph import END, START, MessagesState, StateGraph

    builder = StateGraph(MessagesState)
    builder.add_node("respond", lambda state: {"messages": []})
    builder.add_edge(START, "respond")
    builder.add_edge("respond", END)
    app = (
        rb2.create_app()
        .add_agent(Agent("test"), name="pydantic")
        .add_agent(OpenAIAgent(name="Support"), name="openai")
        .add_agent(builder.compile(), name="graph")
    )
    frameworks = {name: registration.framework for name, registration in app.agents().items()}
    assert frameworks == {"pydantic": "pydantic_ai", "openai": "openai_agents", "graph": "langgraph"}


def test_inference_reads_adapter_metadata_before_loading_adapters():
    from agents import Agent as OpenAIAgent
    from rb2.core.registration import _frameworks_for_type

    assert "pydantic_ai" in _frameworks_for_type(Agent)
    assert "openai_agents" not in _frameworks_for_type(Agent)
    assert "openai_agents" in _frameworks_for_type(OpenAIAgent)
    assert "pydantic_ai" not in _frameworks_for_type(OpenAIAgent)
    assert _frameworks_for_type(str) == []


def test_explicit_framework_is_never_replaced_by_inference():
    from agents import Agent as OpenAIAgent

    app = rb2.create_app()
    with pytest.raises(TypeError, match="support.*pydantic_ai.*agents"):
        app.add_agent(OpenAIAgent(name="Support"), name="support", framework="pydantic_ai")
    assert app.agents() == {}


def test_factories_and_functions_keep_the_pydantic_default_without_calling_the_factory():
    calls = []

    def build():
        calls.append(1)
        raise AssertionError("factory called during registration")

    async def handler(user_input):
        yield user_input

    app = rb2.create_app().add_agent(factory=build, name="built").agent(name="custom", handler=handler)
    assert {name: r.framework for name, r in app.agents().items()} == {"built": "pydantic_ai", "custom": "pydantic_ai"}
    assert calls == []


def test_channel_handler_inherits_the_inferred_framework():
    from agents import Agent as OpenAIAgent

    app = rb2.create_app().add_agent(OpenAIAgent(name="Web"), name="support")
    original = app.agents()
    with pytest.raises(TypeError, match="support.*openai_agents.*pydantic_ai"):
        app.add_agent(Agent("test"), name="support", channel="slack")
    assert app.agents() == original
    app.add_agent(OpenAIAgent(name="Slack"), name="support", channel="slack")
    registration = app.agents()["support"]
    assert registration.framework == "openai_agents" and set(registration.channel_handlers) == {"slack"}


def test_ambiguous_inference_is_refused_without_changing_the_registry(monkeypatch):
    from types import SimpleNamespace

    from rb2.adapter import AgentRunner
    from rb2.core import registration

    class Shared:
        pass

    runner = AgentRunner(Shared, lambda *args: None)
    monkeypatch.setattr(registration, "_frameworks_for_type", lambda cls: ["alpha", "beta"])
    monkeypatch.setattr(registration, "adapter_module", lambda framework: SimpleNamespace(agent_runner=runner))
    app = rb2.create_app()
    with pytest.raises(ValueError, match="support.*alpha, beta.*framework="):
        app.add_agent(Shared(), name="support")
    assert app.agents() == {}
