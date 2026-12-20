"""Cross-package contracts that the signature snapshots cannot check."""

import importlib
import inspect
from importlib.metadata import EntryPoint

import pytest
import rb2
from rb2.adapter import AgentAdapter
from rb2.core.runtime import AgentRuntime
from rb2.ext import Extension, Policy, Server, unique_entry_points
from rb2.ext.identity import AccessPolicy, LinkedIdentities, ScopeSource


def test_author_imports_and_named_factories():
    from rb2.annotations import annotations
    from rb2.otel import otel
    from rb2.pets import extension, pets

    assert AgentAdapter is rb2.AgentAdapter
    assert {cls.__name__ for cls in (AccessPolicy, LinkedIdentities, ScopeSource)} == {
        "AccessPolicy",
        "LinkedIdentities",
        "ScopeSource",
    }
    assert pets is extension
    for factory in (annotations, otel, pets):
        assert factory().id == factory.__name__


@pytest.mark.parametrize("sdk", ["claude", "langgraph", "openai", "pi", "pydantic", "ragbits"])
def test_adapter_context_uses_explicit_capability_and_placement(sdk):
    render = importlib.import_module(f"rb2.adapters.{sdk}").build_context
    capability = rb2.Capability(
        context=[
            rb2.ContextBlock("a.fact", "second", str, "turn"),
            rb2.ContextBlock("b.fact", "first", str),
        ]
    )
    assert render(capability=capability) == "first\n\nsecond"
    assert render(placement="turn", capability=capability) == "second"


def test_tool_signature_distinguishes_inference_from_no_schema():
    def answer(value: str) -> int:
        return len(value)

    inspect.signature(rb2.declare_tool).bind(answer, name="answer")
    assert rb2.declare_tool(answer, name="answer").output_schema == {"type": "integer"}
    assert rb2.declare_tool(answer, name="answer", output_type=rb2.UNSPECIFIED).output_schema is None
    with pytest.raises(TypeError, match="hidden_parameters"):
        rb2.declare_tool(answer, name="answer", hidden_parameters="value")


def test_registration_rejects_bad_signatures_without_mutating_the_registry():
    app = rb2.create_app()

    async def wrong(user_input):
        yield user_input

    async def coroutine(**kwargs):
        return kwargs

    async def handler(**kwargs):
        yield kwargs

    with pytest.raises(TypeError, match="agui_history"):
        app.agent(wrong)
    with pytest.raises(TypeError, match="async iterator"):
        app.agent(handler=coroutine)
    with pytest.raises(TypeError, match="extensions"):
        app.agent(handler=handler, extensions="search")
    assert app.agents() == {}
    assert app.agent(handler=handler) is app
    with pytest.raises(TypeError, match="agui_history"):
        app.agent(name="handler", channel="web", handler=wrong)


def test_partial_upload_updates_and_explicit_reset():
    app = rb2.create_app().set_uploads(max_count=2, allowed_mime_types=["image/png"])
    app.set_uploads(False).set_uploads(max_bytes=200)
    limits = app.upload_limits()
    assert (limits.max_count, limits.max_bytes, limits.allowed_mime_types) == (2, 200, ("image/png",))
    assert app.reset_upload_limits() is app
    assert app.upload_limits() is None and app.uploads_enabled()


def test_single_strings_are_not_lists():
    web = rb2.WebChannel()
    with pytest.raises(TypeError, match="starters"):
        web.set_conversation_starters("hello")
    with pytest.raises(TypeError, match="themes"):
        web.set_themes("forest")
    with pytest.raises(TypeError, match="features"):
        rb2.create_app().configure("settings")


def test_duplicate_entry_points_are_resolved_before_loading(monkeypatch):
    entries = [EntryPoint("same", "b:factory", "demo")] * 2
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda *, group: entries)
    assert unique_entry_points("demo") == entries[:1]
    entries.append(EntryPoint("same", "a:factory", "demo"))
    for _ in range(2):
        with pytest.raises(ValueError, match="demo.*same.*a:factory.*b:factory"):
            unique_entry_points("demo")
        entries.reverse()


@pytest.mark.parametrize("method", ["inspect_features", "fastapi"])
def test_inspection_and_build_reject_invalid_policies_and_flags(method, monkeypatch):
    monkeypatch.setattr("rb2.serve.configuration.discover_extensions", lambda: {})
    app = rb2.create_app()
    for name in ("alpha", "beta"):
        app.use(Extension(id=name, policy=Policy(agent_assignment=object)))
    with pytest.raises(ValueError, match="alpha, beta.*agent assignment"):
        getattr(app, method)()

    app = rb2.create_app().configure([rb2.behind_feature_flag(Extension(id="probe"))]).disable("probe")
    with pytest.raises(ValueError, match="behind a feature flag"):
        getattr(app, method)()


async def test_feature_presence_is_distinct_from_availability(monkeypatch):
    monkeypatch.setattr("rb2.serve.configuration.discover_extensions", lambda: {})
    active = Extension(id="active")
    inert = Extension(id="inert", server=Server(config=lambda: {"enabled": False}))
    flagged = Extension(id="flagged")
    app = rb2.create_app().configure([active, inert, rb2.behind_feature_flag(flagged, default=False)])
    plan = app.inspect_features()
    assert plan.explain("active").available_by_default
    for name in ("inert", "flagged"):
        assert plan.explain(name).enabled and not plan.explain(name).available_by_default
    runtime = AgentRuntime(extensions={ext.id: ext for ext in (active, inert)})
    assert await runtime.feature_enabled("active")
    assert not await runtime.feature_enabled("inert")
    assert not await runtime.feature_enabled("absent")


def test_agui_openapi_describes_bounded_input_and_event_stream():
    doc = rb2.create_app().fastapi(extensions={}).openapi()
    post = doc["paths"]["/agui"]["post"]
    assert post["requestBody"]["required"]
    schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert {"threadId", "runId", "messages"} <= set(schema["properties"])
    for item in schema["properties"]["messages"]["items"]["oneOf"]:
        target = doc
        for key in item["$ref"].split("/")[1:]:
            target = target[key.replace("~1", "/").replace("~0", "~")]
        assert "role" in target["properties"]
    assert set(post["responses"]["200"]["content"]) == {"text/event-stream"}
    assert {"413", "422", "429"} <= post["responses"].keys()
