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


def _unstreamed(ctx):  # a structural adapter stub never asked for a turn
    raise AssertionError("not streamed")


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

    async def wrong(user_input, agent_histroy):
        yield agent_histroy

    async def positional(user_input, /):
        yield user_input

    def synchronous(user_input):
        yield user_input

    async def coroutine(**kwargs):
        return kwargs

    async def handler(**kwargs):
        yield kwargs

    with pytest.raises(TypeError, match="wrong.*agent_histroy.*agent_history"):
        app.agent(wrong)
    with pytest.raises(TypeError, match="positional[ -]only"):
        app.agent(positional)
    with pytest.raises(TypeError, match="async iterator"):
        app.agent(synchronous)
    with pytest.raises(TypeError, match="async iterator"):
        app.agent(handler=coroutine)
    with pytest.raises(TypeError, match="extensions"):
        app.agent(handler=handler, extensions="search")
    assert app.agents() == {}
    assert app.agent(handler=handler) is app
    with pytest.raises(TypeError, match="agent_histroy"):
        app.agent(name="handler", channel="web", handler=wrong)
    assert app.agents()["handler"].channel_handlers == {}


async def test_short_handlers_keep_the_decorated_function_and_the_full_adapter_contract():
    app = rb2.create_app()

    async def answer(user_input, *, settings, prefix="reply"):
        yield prefix, user_input, settings

    assert app.agent(answer) is answer

    @app.agent(name="answer", channel="slack")
    async def on_slack(*, user_context):
        yield user_context.channel_id

    async def full(user_input, **other):
        yield user_input, other

    assert app.agent(handler=full) is app
    assert app.agents()["full"].fn is full
    inputs = dict(
        user_input="hi",
        agent_history=[],
        agui_history=[],
        settings={"tone": "brief"},
        user_context=rb2.UserContext("tenant", "conversation", channel_id="slack"),
    )
    registration = app.agents()["answer"]
    assert inspect.unwrap(registration.fn) is answer
    assert inspect.unwrap(registration.for_channel("slack").fn) is on_slack
    assert [item async for item in registration.fn(**inputs)] == [("reply", "hi", {"tone": "brief"})]
    assert [item async for item in registration.for_channel("slack").fn(**inputs)] == ["slack"]
    assert [item async for item in full(**inputs)] == [("hi", {k: v for k, v in inputs.items() if k != "user_input"})]


def test_openai_build_input_distinguishes_content_from_a_complete_input_list():
    from ag_ui.core import ImageInputContent
    from rb2.adapters.openai import build_input

    who = rb2.UserContext("tenant", "conversation")
    assert build_input("hello", who) == "hello"
    assert build_input("hello", who, agent_history=[]) == [{"role": "user", "content": "hello"}]
    prior = [{"role": "assistant", "content": "previous"}]
    resume = build_input("", who, agent_history=prior)
    assert resume == prior and resume is not prior

    who.attachments = (ImageInputContent(source={"type": "url", "value": "https://example.org/a.png"}),)
    parts = build_input("", who)
    assert parts == [{"type": "input_image", "image_url": "https://example.org/a.png"}]
    assert build_input("", who, agent_history=prior) == [*prior, {"role": "user", "content": parts}]
    assert len(prior) == 1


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


def test_core_read_routes_document_responses_and_refusals():
    from rb2.web import WebChannel

    doc = rb2.create_app().fastapi(extensions={"web": WebChannel().extension()}).openapi()
    schemas = doc["components"]["schemas"]

    def body(path, status="200", media="application/json"):
        return doc["paths"][path]["get"]["responses"][status]["content"][media]["schema"]

    for path, model in {
        "/api/conversations": "ConversationList",
        "/api/conversations/replay": "ConversationReplay",
        "/api/conversations/activity": "ConversationActivity",
        "/api/conversations/usage": "ConversationUsage",
        "/health": "Health",
        "/api/config": "WebConfig",
    }.items():
        assert body(path) == {"$ref": f"#/components/schemas/{model}"}
        # Extensions add keys on the way out, so every documented payload stays open.
        assert schemas[model]["additionalProperties"] is True
    for path in ("/api/conversations/replay", "/api/conversations/activity", "/api/conversations/usage"):
        responses = doc["paths"][path]["get"]["responses"]
        assert {"401", "404", "422"} <= responses.keys()
        assert body(path, "404") == {"$ref": "#/components/schemas/ErrorResponse"}
    assert "sections" not in schemas["ConversationList"]["required"]

    blob = doc["paths"]["/blobs/{blob_id}"]["get"]["responses"]
    assert blob["200"]["content"] == {"*/*": {"schema": {"type": "string", "format": "binary"}}}
    assert {"Content-Disposition", "X-Content-Type-Options"} <= blob["200"]["headers"].keys()
    assert {"401", "404"} <= blob.keys()


@pytest.mark.parametrize("sdk", ["claude", "langgraph", "openai", "pi", "pydantic", "ragbits"])
def test_adapter_tools_and_context_select_the_same_capability(sdk):
    from rb2.core.capability import reset_turn_capabilities, set_turn_capabilities

    adapter = importlib.import_module(f"rb2.adapters.{sdk}")

    def double(value: int) -> int:
        return value * 2

    def capability(name):
        spec = rb2.declare_tool(double, name=name, description="Double").bind(double)
        return rb2.Capability(tools=[spec], context=[rb2.ContextBlock("test.fact", name, str)])

    def names(result):
        if sdk == "claude":
            server, allowed = result
            assert (server is None) == (not allowed)
            return [name.removeprefix("mcp__capabilities__") for name in allowed]
        if sdk == "pi":
            return [item["name"] for item in result]
        if sdk == "pydantic":
            return [name for toolset in result for name in toolset.tools]
        return [tool.name for tool in result]

    explicit = capability("explicit")
    assert names(adapter.build_tools()) == []
    assert names(adapter.build_tools(capability=explicit)) == ["explicit"]
    token = set_turn_capabilities(capability("ambient"))
    try:
        assert names(adapter.build_tools()) == ["ambient"]
        assert names(adapter.build_tools(capability=None)) == ["ambient"]
        assert names(adapter.build_tools(capability=explicit)) == ["explicit"]
        assert adapter.build_context(capability=explicit) == "explicit"
        assert names(adapter.build_tools(capability=rb2.Capability())) == []
        assert adapter.build_context(capability=rb2.Capability()) == ""
    finally:
        reset_turn_capabilities(token)


@pytest.mark.parametrize(
    ("kwargs", "parameter"),
    [
        ({"name": ""}, "agent name"),
        ({"name": "  "}, "agent name"),
        ({"framework": ""}, "framework"),
        ({"channel": " "}, "channel"),
        ({"extensions": ["files", "bad-id"]}, r"extensions\[1\]"),
    ],
)
def test_invalid_agent_options_never_register_a_fallback(kwargs, parameter):
    async def handler(**kwargs):
        yield kwargs

    app = rb2.create_app()
    with pytest.raises(ValueError, match=parameter):
        app.agent(handler=handler, **kwargs)
    assert app.agents() == {}


def test_invalid_adapter_override_leaves_the_channel_free():
    from types import SimpleNamespace

    from rb2.adapter import MemoryPolicy

    primary = SimpleNamespace(sdk="travel", stream=_unstreamed)
    app = rb2.create_app().add_adapter(primary)
    with pytest.raises(ValueError, match="memory policy"):
        app.add_adapter(
            SimpleNamespace(sdk="travel", stream=_unstreamed, memory_policy=MemoryPolicy.SELF_MANAGED), channel="web"
        )
    with pytest.raises(ValueError, match="channel"):
        app.add_adapter(primary, channel="")
    app.add_adapter(primary, channel="web")
    assert app.agents()["travel"].by_channel == {"web": primary}


def test_adapters_without_a_callable_stream_fail_at_registration_and_build(monkeypatch):
    from types import SimpleNamespace

    from rb2.serve.app import build_fastapi_app

    monkeypatch.setattr("rb2.serve.configuration.discover_extensions", lambda: {})

    class ThirdParty:  # structural, inherits nothing from ragbits
        sdk = "third"

        def stream(self, ctx):
            raise AssertionError("not streamed")

    broken = {
        "no stream": SimpleNamespace(sdk="travel"),
        "stream of type str": SimpleNamespace(sdk="travel", stream="run"),
    }
    app = rb2.create_app()
    for found, adapter in broken.items():
        with pytest.raises(TypeError, match=f"adapter 'travel'.*callable stream.*{found}"):
            app.add_adapter(adapter)
        with pytest.raises(TypeError, match="adapter 'travel'.*callable stream"):
            app.fastapi(adapters={"travel": adapter}, extensions={})
        with pytest.raises(TypeError, match="adapter 'travel'.*callable stream"):
            build_fastapi_app(adapters={"travel": adapter}, extensions={})
    third = type("Third", (ThirdParty,), {"sdk": "travel"})
    with pytest.raises(TypeError, match="adapter 'travel' is the class .*Third; pass an instance"):
        app.add_adapter(third)
    assert app.agents() == {}

    app.add_adapter(ThirdParty())
    primary = SimpleNamespace(sdk="third", stream=_unstreamed)
    with pytest.raises(TypeError, match="callable stream"):
        app.add_adapter(SimpleNamespace(sdk="third"), channel="web")
    assert app.agents()["third"].by_channel == {}
    app.add_adapter(primary, channel="web")
    assert app.fastapi(extensions={}).state.configuration.adapters["third"].by_channel == {"web": primary}


def test_inspection_checks_declared_frameworks_from_metadata_without_loading(monkeypatch):
    from rb2.core.registration import ADAPTER_GROUP

    monkeypatch.setattr("rb2.serve.configuration.discover_extensions", lambda: {})
    # Loading this target would fail, so passing inspection proves nothing was imported.
    declared = [EntryPoint("present", "rb2_tests_absent_adapter_module", ADAPTER_GROUP)]
    real = importlib.metadata.entry_points
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group: declared if group == ADAPTER_GROUP else real(group=group),
    )

    async def orphan(user_input):
        yield  # pragma: no cover

    built = []
    app = rb2.create_app().agent(handler=orphan, name="orphan", framework="present")
    app.add_adapter(type("Ready", (), {"sdk": "ready", "stream": lambda self, ctx: built.append(ctx)})())
    app.inspect_features()
    assert built == []

    app.agent(handler=orphan, name="typo", framework="presnet")
    with pytest.raises(ImportError, match="agent 'typo': no adapter for framework 'presnet'.*installed: present"):
        app.inspect_features()

    declared.append(EntryPoint("present", "rb2_tests_other_adapter_module", ADAPTER_GROUP))
    with pytest.raises(ImportError, match="agent 'orphan'.*more than one adapter distribution"):
        rb2.create_app().agent(handler=orphan, name="orphan", framework="present").inspect_features()


def test_configuration_batch_is_atomic_and_identifies_the_bad_entry(monkeypatch):
    from rb2.ext.channel import Channel
    from rb2.ext.theme import Palette, Theme

    monkeypatch.setattr("rb2.serve.configuration.discover_extensions", lambda: {})
    original = Extension("original")
    app = rb2.create_app().use(original)
    batch = [
        rb2.disabled("original"),
        rb2.behind_feature_flag(Extension("flagged")),
        Extension("branded", channel=Channel(), theme=Theme(light=Palette())),
    ]
    with pytest.raises(ValueError, match=r"features\[3\].*channel"):
        app.configure([*batch, rb2.behind_feature_flag(Extension("invalid", channel=Channel()))])
    with pytest.raises(ValueError, match=r"features\[3\].*bad-id"):
        app.configure([*batch, Extension("bad-id")])
    with pytest.raises(TypeError, match=r"features\[3\].*str"):
        app.configure([*batch, "search"])

    def broken():
        yield from batch
        raise RuntimeError("source stopped")

    with pytest.raises(RuntimeError, match="source stopped"):
        app.configure(broken())
    assert app.feature_flags() == app.channels() == app.themes() == {}
    plan = app.inspect_features()
    assert plan.explain("original").enabled
    assert {feature.id for feature in plan.features if feature.overridden} == {"original"}


def test_configuration_resolves_once_and_replaces_all_parts():
    from rb2.ext.channel import Channel
    from rb2.ext.theme import Palette, Theme

    combined = Extension("custom", channel=Channel(), theme=Theme(light=Palette()))

    class Source:
        calls = 0

        def as_extension(self):
            self.calls += 1
            return combined

    source = Source()
    app = rb2.create_app()
    assert app.configure(iter([source])) is app
    assert source.calls == 1
    assert app.channel("custom") is app.themes()["custom"] is combined
    app.use(Extension("custom"))
    assert app.channels() == app.themes() == {}
    app.add_theme(combined)
    assert app.channel("custom") is combined
    app.configure([Extension("custom")])
    assert app.channels() == app.themes() == {}
    app.add_channel(combined)
    assert app.themes()["custom"] is combined


def test_boolean_switches_refuse_truthy_strings_before_applying_changes():
    app = rb2.create_app()
    with pytest.raises(TypeError, match="enabled"):
        app.set_uploads("false", max_count=1)
    assert not app.uploads_enabled() and app.upload_limits() is None
    with pytest.raises(TypeError, match="debug"):
        app.configure([rb2.in_debug(Extension("normal"), debug=rb2.disabled("normal"))], debug="false")


def test_invalid_adapter_has_the_same_diagnostic_at_both_entry_points():
    app = rb2.create_app()
    with pytest.raises(TypeError, match="adapter.sdk"):
        app.add_adapter(object())
    with pytest.raises(TypeError, match="adapter.sdk"):
        app.fastapi(adapters={"demo": object()}, extensions={})
    assert app.agents() == {}


@pytest.mark.parametrize(("invalid", "error"), [(None, TypeError), ("  ", ValueError)])
def test_bad_list_entries_identify_the_index_and_keep_prior_settings(invalid, error):
    web = rb2.WebChannel().set_themes(["default"]).set_conversation_starters(["Hi"])
    app = rb2.create_app().set_uploads(allowed_mime_types=["image/png"])
    with pytest.raises(error, match=r"starters\[1\]"):
        web.set_conversation_starters(["Hello", invalid])
    with pytest.raises(error, match=r"themes\[1\]"):
        web.set_themes(["other", invalid])
    with pytest.raises(error, match=r"allowed_mime_types\[1\]"):
        app.set_uploads(False, allowed_mime_types=["image/jpeg", invalid])
    assert web.ui.conversation_starters == ["Hi"]
    assert web.ui.themes == ["default"] and web.ui.default_theme == "default"
    assert app.uploads_enabled() and app.upload_limits().allowed_mime_types == ("image/png",)
