"""Pure tests for the rb2-otel phase-1 instrumentation (no network, no Langfuse).

Spans are captured with an in-memory exporter installed as the global tracer provider, so
``turn_span`` records into it exactly as it would against a real OTLP exporter — without touching
``setup_otel``/``setup_langfuse`` (which would open a real OTLP connection).
"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from rb2.otel import record_error, turn_span
from rb2.otel.config import otel_enabled, otlp_endpoint, service_name
from rb2.otel.langfuse import langfuse_configured, langfuse_otlp_target


@pytest.fixture(scope="session")
def _exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)  # once per process — no setup_otel needed
    return exporter


@pytest.fixture
def spans(_exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    _exporter.clear()
    return _exporter


def _ctx(**overrides):
    base = dict(
        conversation_id="conv-1",
        tenant_id="tenant-1",
        provider="anthropic",
        model="claude-haiku-4-5",
        usage={
            "input_tokens": 918,
            "output_tokens": 155,
            "total_tokens": 1073,
            "cached_tokens": 0,
            "tool_calls": 2,
            "total_cost_usd": 0.0017,
        },
    )
    base.update(overrides)
    return SimpleNamespace(**base)


# --- turn_span attribute mapping ------------------------------------------------------------------


def test_turn_span_maps_ctx_to_gen_ai_attributes(spans):
    with turn_span(_ctx()):
        pass

    (span,) = spans.get_finished_spans()
    assert span.name == "agui.turn"
    a = span.attributes
    # identity + Langfuse session (no user dimension — real user ids stay out of the backend)
    assert a["conversation.id"] == "conv-1"
    assert a["tenant.id"] == "tenant-1"
    assert a["langfuse.session.id"] == "conv-1"
    assert "langfuse.user.id" not in a
    # gen_ai semantic conventions
    assert a["gen_ai.system"] == "anthropic"
    assert a["gen_ai.request.model"] == "claude-haiku-4-5"
    assert a["gen_ai.response.model"] == "claude-haiku-4-5"
    assert a["gen_ai.usage.input_tokens"] == 918
    assert a["gen_ai.usage.output_tokens"] == 155
    assert a["gen_ai.usage.total_tokens"] == 1073
    assert a["gen_ai.usage.tool_calls"] == 2


def test_turn_span_skips_none_attributes(spans):
    # A turn that failed before the adapter filled ctx: provider/model unknown, usage empty.
    with turn_span(_ctx(provider=None, model=None, usage={})):
        pass

    (span,) = spans.get_finished_spans()
    assert "gen_ai.system" not in span.attributes
    assert "gen_ai.request.model" not in span.attributes
    assert "gen_ai.usage.input_tokens" not in span.attributes
    # identity is still recorded
    assert span.attributes["conversation.id"] == "conv-1"


def test_turn_span_partial_usage_maps_only_present_keys(spans):
    with turn_span(_ctx(usage={"input_tokens": 42})):
        pass

    (span,) = spans.get_finished_spans()
    assert span.attributes["gen_ai.usage.input_tokens"] == 42
    assert "gen_ai.usage.output_tokens" not in span.attributes


# --- error path -----------------------------------------------------------------------------------


def test_record_error_records_only_the_exception_type_not_its_text(spans):
    # The raw message must never reach the (external) trace backend — provider errors quote content.
    with turn_span(_ctx()) as span:
        record_error(span, ValueError("boom: secret prompt fragment https://api/x?key=SECRET"))

    (span,) = spans.get_finished_spans()
    assert span.status.status_code is trace.StatusCode.ERROR
    assert span.status.description == "ValueError"  # class name only
    assert span.attributes["error.type"] == "ValueError"
    # no record_exception event, and the raw message text appears nowhere on the span
    assert not any(e.name == "exception" for e in span.events)
    blob = repr(dict(span.attributes)) + repr(span.status.description) + repr([e.name for e in span.events])
    assert "SECRET" not in blob and "secret prompt fragment" not in blob
    # usage attributes are still applied on exit even after an error
    assert span.attributes["gen_ai.usage.input_tokens"] == 918


# --- privacy contract: the span attribute allowlist -----------------------------------------------


def test_span_attributes_stay_within_the_no_content_allowlist(spans):
    """The tracing design captures NO content: a regression that adds e.g. the user message or email
    to the span must fail here. A fully-populated turn (usage + an error) may set only these keys."""
    allowed = {
        "conversation.id",
        "tenant.id",
        "langfuse.session.id",
        "error.type",
        "gen_ai.system",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.total_tokens",
        "gen_ai.usage.cached_tokens",
        "gen_ai.usage.tool_calls",
        "gen_ai.usage.cost_usd",
    }
    with turn_span(_ctx()) as span:
        record_error(span, ValueError("boom"))

    (span,) = spans.get_finished_spans()
    assert set(span.attributes) <= allowed, f"unexpected span attribute(s): {set(span.attributes) - allowed}"
    # the mislabeled per-"user" dimension is gone (it silently meant per-org)
    assert "langfuse.user.id" not in span.attributes


# --- langfuse target ------------------------------------------------------------------------------


def test_langfuse_otlp_target_endpoint_and_basic_auth(monkeypatch):
    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-abc")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-xyz")

    endpoint, headers = langfuse_otlp_target()

    assert endpoint == "http://localhost:3000/api/public/otel"
    scheme, token = headers["Authorization"].split()
    assert scheme == "Basic"
    assert base64.b64decode(token).decode() == "pk-lf-abc:sk-lf-xyz"


@pytest.mark.parametrize(
    "public,secret,expected",
    [("pk", "sk", True), ("pk", "", False), ("", "sk", False), ("", "", False)],
)
def test_langfuse_configured_requires_both_keys(monkeypatch, public, secret, expected):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", public)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", secret)
    assert langfuse_configured() is expected


def test_langfuse_host_trailing_slash_stripped(monkeypatch):
    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:3000/")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")

    endpoint, _ = langfuse_otlp_target()
    assert endpoint == "http://localhost:3000/api/public/otel"


# --- config ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("value,expected", [("1", True), ("true", True), ("ON", True), ("0", False), ("", False)])
def test_otel_enabled_reads_env(monkeypatch, value, expected):
    monkeypatch.setenv("OTEL_ENABLED", value)
    assert otel_enabled() is expected


def test_config_defaults(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    assert otlp_endpoint() == "http://localhost:4318"
    assert service_name() == "ragbits-serve"
