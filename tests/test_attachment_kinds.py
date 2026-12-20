"""An adapter's declared attachment kinds: refused before a blob is written, undeclared accepts all."""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.adapter import AgentRunner
from rb2.core.adapter import ATTACHMENT_KINDS, attachment_kinds_of, normalize_attachment_kinds
from rb2.core.artifacts import reject_attachment_kinds
from rb2.core.registration import ChannelRoutedAdapter, build_adapters_for, validate_adapter_names
from rb2.history.tables import BLOBS

from tests.test_serve_api import StubAdapter, _resume_payload, _sse_events, _upload_payload


def _part(kind: str, name: str = "file"):
    return SimpleNamespace(type=kind, source=SimpleNamespace(type="data"), metadata={"name": name})


class DocumentsOnly(StubAdapter):
    sdk = "docs"
    attachment_kinds = frozenset({"document"})


def test_undeclared_kinds_accept_everything():
    assert attachment_kinds_of(StubAdapter()) is None
    assert reject_attachment_kinds([_part(kind) for kind in sorted(ATTACHMENT_KINDS)], None) is None


def test_declared_kinds_refuse_others_with_the_stable_code():
    assert reject_attachment_kinds([_part("document")], frozenset({"document"})) is None
    message, code = reject_attachment_kinds([_part("document"), _part("audio", "memo.mp3")], frozenset({"document"}))
    assert code == "attachment_type_not_allowed"
    assert "memo.mp3" in message and "audio" in message
    message, code = reject_attachment_kinds([_part("image")], frozenset())
    assert code == "attachment_type_not_allowed" and "does not accept attachments" in message


@pytest.mark.parametrize(
    ("kinds", "error"),
    [("image", TypeError), (["image", 1], TypeError), (iter(["image"]), TypeError), ({"pdf"}, ValueError)],
)
def test_malformed_declarations_fail_at_registration(kinds, error):
    adapter = StubAdapter()
    adapter.attachment_kinds = kinds
    with pytest.raises(error, match="'stub'"):
        validate_adapter_names({"stub": adapter})
    with pytest.raises(error):
        AgentRunner(object, lambda *args: None, attachment_kinds=kinds)


def test_agent_runner_normalizes_and_keeps_positional_arguments():
    runner = AgentRunner(object, lambda *args: None, False, None, ["image", "image"])
    assert runner.attachment_kinds == frozenset({"image"})
    assert AgentRunner(object, lambda *args: None).attachment_kinds is None
    assert normalize_attachment_kinds(None, owner="x") is None


def test_native_agents_declare_their_runners_kinds_and_functions_declare_nothing():
    from agents import Agent as OpenAIAgent

    app = rb2.create_app().add_agent(
        OpenAIAgent(name="a", model="gpt-4o-mini"), name="native", framework="openai_agents"
    )

    @app.agent(name="native", channel="slack")
    def in_slack(user_input, user_context):
        raise AssertionError("not run")

    @app.agent(name="custom", framework="openai_agents")
    def custom(user_input, user_context):
        raise AssertionError("not run")

    adapters = build_adapters_for(app.agents())
    routed = adapters["native"]
    assert isinstance(routed, ChannelRoutedAdapter)
    assert attachment_kinds_of(routed.adapter_for("web")) == frozenset({"image", "document"})
    # A channel's own function may read any kind off user_context.attachments.
    assert attachment_kinds_of(routed.adapter_for("slack")) is None
    assert attachment_kinds_of(adapters["custom"]) is None


def test_stock_adapters_declare_what_they_can_deliver():
    from rb2.adapters.claude import ClaudeAgentAdapter
    from rb2.adapters.langgraph import LangGraphFunctionAdapter
    from rb2.adapters.langgraph import agent_runner as langgraph_runner
    from rb2.adapters.openai import OpenAIAgentAdapter
    from rb2.adapters.pi import PiAgentAdapter
    from rb2.adapters.pydantic import PydanticAgentAdapter
    from rb2.adapters.pydantic import agent_runner as pydantic_runner
    from rb2.adapters.ragbits.adapter import RagbitsAgentAdapter
    from rb2.adapters.ragbits.adapter import agent_runner as ragbits_runner

    images_and_documents = frozenset({"image", "document"})
    assert ClaudeAgentAdapter.attachment_kinds == images_and_documents
    assert OpenAIAgentAdapter.attachment_kinds == images_and_documents
    assert PiAgentAdapter.attachment_kinds == images_and_documents
    assert RagbitsAgentAdapter.attachment_kinds == images_and_documents
    assert ragbits_runner.attachment_kinds == images_and_documents
    assert PydanticAgentAdapter.attachment_kinds == ATTACHMENT_KINDS
    assert pydantic_runner.attachment_kinds == ATTACHMENT_KINDS
    assert LangGraphFunctionAdapter.attachment_kinds == frozenset()
    assert langgraph_runner.attachment_kinds == frozenset()


def test_ragbits_chat_interface_with_an_upload_handler_accepts_every_kind():
    from rb2.adapters.ragbits.chat_interface import RagbitsChatAdapter

    def adapter(handler, in_context=False):
        interface = SimpleNamespace(upload_handler=handler)
        return RagbitsChatAdapter(interface=interface, attachments_in_context=in_context)

    assert adapter(None).attachment_kinds == frozenset({"image", "document"})
    assert adapter(lambda upload: None).attachment_kinds is None
    # Context delivery refuses audio and video before the handler runs.
    assert adapter(lambda upload: None, in_context=True).attachment_kinds == frozenset({"image", "document"})


def _blobs(db_conn, tenant):
    with db_conn.read() as view:
        return list(view.prefix(BLOBS, tenant))


def test_unsupported_attachment_is_refused_before_any_blob_write(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    application = rb2.create_app().set_uploads(True)
    app = application.fastapi(adapters={"stub": StubAdapter(), "docs": DocumentsOnly()}, db=db_conn)
    with TestClient(app) as client:
        payload = _upload_payload("conv-kinds-refused", "look", b"PNG")
        payload["forwardedProps"] = {"agent": "docs"}
        events = _sse_events(client.post("/agui", json=payload).text)
        assert [event["type"] for event in events] == ["RUN_ERROR"]
        assert events[0]["code"] == "attachment_type_not_allowed"
        assert _blobs(db_conn, tenant) == []

        # An adapter that declares nothing keeps accepting the same file.
        events = _sse_events(client.post("/agui", json=_upload_payload("conv-kinds-ok", "look", b"PNG")).text)
        assert events[-1]["type"] == "RUN_FINISHED"
        assert len(_blobs(db_conn, tenant)) == 1


def test_a_resume_is_not_refused_for_its_replayed_files(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = rb2.create_app().set_uploads(True).fastapi(adapters={"docs": DocumentsOnly()}, db=db_conn)
    png = {
        "type": "image",
        "source": {"type": "data", "value": base64.b64encode(b"PNG").decode(), "mimeType": "image/png"},
    }
    payload = _resume_payload("conv-kinds-resume", [png])
    payload["forwardedProps"] = {"agent": "docs"}
    with TestClient(app) as client:
        events = _sse_events(client.post("/agui", json=payload).text)
    assert events[-1]["type"] == "RUN_FINISHED"
