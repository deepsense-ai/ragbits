"""Public adapter boundaries exercised through served turns with offline SDKs."""

from types import SimpleNamespace

import pytest
import rb2
from claude_agent_sdk import ResultMessage
from fastapi.testclient import TestClient
from pydantic_ai import Agent
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.messages import UserPromptPart
from pydantic_ai.models.test import TestModel as OfflineModel
from rb2.adapter import ToolSpec
from rb2.adapters.claude import ClaudeAgentAdapter
from rb2.adapters.openai.adapter import OpenAIFunctionAdapter
from rb2.adapters.openai.connected_tools import build_tools
from rb2.adapters.pydantic import PydanticAgentAdapter
from rb2.core.artifacts import reject_attachments
from rb2.core.capability import Capability, reset_turn_capabilities, set_turn_capabilities
from rb2.settings import settings

from tests.test_serve_api import _run_payload, _sse_events, _turn_rows, _upload_payload


@pytest.fixture(autouse=True)
def isolated_user(tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)


def serve(db, adapter):
    return TestClient(rb2.create_app().add_adapter(adapter).fastapi(db=db, extensions={}))


def turn(client, text):
    payload = _run_payload("conversation", text, agent="travel", run_id=text)
    payload["messages"][0]["id"] = f"user-{text}"
    response = client.post("/agui", json=payload)
    assert response.status_code == 200
    return _sse_events(response.text)


def recording_agent(seen):
    def trim(messages):
        seen.append([p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)])
        return messages[-1:]

    agent = Agent(OfflineModel(), capabilities=[ProcessHistory(trim)])
    return PydanticAgentAdapter(agent=agent, sdk="travel")


def test_history_processor_replaces_the_prior_prefix_after_restart(db_conn):
    seen = []
    for text in ("first", "second", "third"):
        with serve(db_conn, recording_agent(seen)) as client:
            assert turn(client, text)[-1]["type"] == "RUN_FINISHED"
    assert seen == [["first"], ["first", "second"], ["second", "third"]]


def test_empty_journal_does_not_make_replayed_attachments_model_input(db_conn):
    seen = []
    payload = _upload_payload("conversation", "old", b"ABC")
    payload["forwardedProps"]["agent"] = "travel"
    payload["messages"].extend(
        [
            {"role": "assistant", "id": "a1", "content": "answered"},
            {"role": "user", "id": "u2", "content": "fresh"},
        ]
    )
    with serve(db_conn, recording_agent(seen)) as client:
        assert _sse_events(client.post("/agui", json=payload).text)[-1]["type"] == "RUN_FINISHED"
    assert seen == [["fresh"]]


def test_reusing_a_name_for_another_framework_preserves_the_original_memory(db_conn):
    seen = []
    with serve(db_conn, recording_agent(seen)) as client:
        assert turn(client, "first")[-1]["type"] == "RUN_FINISHED"

    async def unreachable(**kwargs):
        pytest.fail("the wrong framework reached the model")
        yield

    for other in (OpenAIFunctionAdapter(unreachable, sdk="travel"), ClaudeAgentAdapter(model="test", sdk="travel")):
        with serve(db_conn, other) as client:
            assert turn(client, other.framework)[-1]["code"] == "memory_format_mismatch"
    with serve(db_conn, recording_agent(seen)) as client:
        assert turn(client, "second")[-1]["type"] == "RUN_FINISHED"
    assert seen[-1] == ["first", "second"]


@pytest.fixture
def claude_resumes(monkeypatch):
    resumes = []

    async def query(*, prompt, options):
        resumes.append(options.resume)
        failed = prompt == "second"
        yield ResultMessage(
            subtype="error_during_execution" if failed else "success",
            is_error=failed,
            duration_ms=1,
            duration_api_ms=1,
            num_turns=1,
            session_id=f"session-{prompt}",
            usage={"input_tokens": 11},
            errors=["private detail"] if failed else None,
        )

    monkeypatch.setattr("rb2.adapters.claude.adapter.query", query)
    monkeypatch.setattr("rb2.adapters.claude.runner.query", query)
    return resumes


def test_claude_error_result_keeps_usage_and_does_not_advance_the_session(db_conn, tenant, claude_resumes):
    with serve(db_conn, ClaudeAgentAdapter(model="test", sdk="travel")) as client:
        assert turn(client, "first")[-1]["type"] == "RUN_FINISHED"
        events = turn(client, "second")
        assert events[-1]["code"] == "claude.run_failed"
        assert "private detail" not in str(events)
        assert not any(e["type"] == "RUN_FINISHED" for e in events)
        row = _turn_rows(db_conn, tenant, "conversation")[-1]
        assert row["status"] == "error"
        assert row["input_tokens"] == 11
        assert turn(client, "third")[-1]["type"] == "RUN_FINISHED"
    assert claude_resumes == [None, "session-first", "session-first"]
    with serve(db_conn, recording_agent([])) as client:
        assert turn(client, "fourth")[-1]["code"] == "memory_format_mismatch"


async def test_history_runner_records_claude_error_usage_without_resuming_failed_session(
    db_conn, tenant, claude_resumes
):
    from rb2.adapter import ClaudeAgentStore, RunFailure
    from rb2.adapters.claude.runner import ask

    store = ClaudeAgentStore(db_conn)
    await ask(store, tenant, "conversation", "first", model="test")
    with pytest.raises(RunFailure, match="Claude could not complete"):
        await ask(store, tenant, "conversation", "second", model="test")
    assert store.get_provider_session_id(tenant, "conversation") == "session-first"
    row = _turn_rows(db_conn, tenant, "conversation")[-1]
    assert (row["status"], row["input_tokens"]) == ("error", 11)
    assert claude_resumes == [None, "session-first"]


@pytest.mark.parametrize(
    ("enabled", "skip", "expected"), [(True, False, {"tone": "calm"}), (False, False, {}), (True, True, {})]
)
def test_excluded_settings_hook_cannot_publish_forwarded_values(db_conn, enabled, skip, expected):
    ext = settings(form={"type": "object", "properties": {"tone": {"type": "string"}}})
    app = rb2.create_app().configure([rb2.behind_feature_flag(ext, default=enabled)])
    seen = []
    agent = Agent(OfflineModel())

    @app.agent(name="travel", framework="pydantic_ai", rest="skip" if skip else None)
    async def handle(user_input, agui_history, agent_history, user_context, settings):
        seen.append(settings)
        async with agent.run_stream_events(user_input) as stream:
            async for event in stream:
                yield event

    payload = _run_payload("conversation", "hello", agent="travel")
    payload["forwardedProps"]["user_settings"] = {"tone": 1, "other": True}
    with TestClient(app.fastapi(extensions={"settings": ext}, db=db_conn)) as client:
        if enabled:
            assert client.put("/api/settings", json={"values": {"tone": "calm"}}).status_code == 200
        assert _sse_events(client.post("/agui", json=payload).text)[-1]["type"] == "RUN_FINISHED"
    assert seen == [expected]


def test_suppressed_adapter_also_suppresses_its_roster(db_conn):
    app = rb2.create_app().add_adapter(recording_agent([]), extensions=["missing"])
    with TestClient(app.fastapi(adapters={}, extensions={}, db=db_conn)) as client:
        assert client.get("/health").status_code == 200


async def test_openai_uses_the_declared_schema_for_generic_handlers():
    async def handler(**kwargs):
        assert rb2.current_tool_call_id() == "call"
        return kwargs["value"] * 2

    spec = ToolSpec(
        name="test__double",
        method_name="double",
        description="Double",
        parameters={"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]},
        handler=handler,
    )
    token = set_turn_capabilities(Capability(tools=[spec]))
    try:
        (tool,) = build_tools()
        assert tool.params_json_schema == spec.parameters
        assert await tool.on_invoke_tool(SimpleNamespace(tool_call_id="call"), '{"value":3}') == 6
        for invalid in ("[]", "{"):
            result = await tool.on_invoke_tool(SimpleNamespace(tool_call_id="call"), invalid)
            assert result == "Tool arguments must be a JSON object."
        assert rb2.current_tool_call_id() is None
    finally:
        reset_turn_capabilities(token)


def test_provider_specific_file_ids_are_not_replayable_urls():
    from rb2.adapters.openai import build_input as openai_input
    from rb2.adapters.pydantic import build_input as pydantic_input

    part = SimpleNamespace(type="document", source=SimpleNamespace(type="file", value="file-1"))
    rejection = reject_attachments([part])
    assert rejection and rejection[1] == "attachment_invalid"
    for build in (pydantic_input, openai_input):
        with pytest.raises(ValueError, match="inline data or a URL"):
            build("read", SimpleNamespace(attachments=[part]))
