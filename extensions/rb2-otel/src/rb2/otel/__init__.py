"""OpenTelemetry observability for the ragbits serving layer (imports as ``rb2.otel``).

It lives entirely above the adapters: the serving layer wraps each turn in an ``agui.turn``
span and fills it from the ``TurnContext`` it already has — provider, model, tokens, status —
using GenAI semantic conventions (``gen_ai.*``); latency is the span's own duration. No per-SDK
code, no adapter changes.

When OTel is disabled, ``setup_otel`` is never called, so the global tracer hands out
non-recording spans: ``turn_span`` still runs, but every ``set_attribute`` is a harmless no-op and
nothing is exported. The serving layer needs no ``if enabled`` branches.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.util.types import AttributeValue
from rb2.ext import Extension
from rb2.otel.config import otlp_endpoint, service_name

__all__ = ["otel", "record_error", "setup_otel", "shutdown_otel", "turn_span"]

_TRACER_NAME = "rb2.otel"
_provider: TracerProvider | None = None


def setup_otel(*, endpoint: str | None = None, headers: Mapping[str, str] | None = None) -> TracerProvider:
    """Install the global tracer provider with a batched OTLP/HTTP exporter. Idempotent.

    Call once at app startup *only when OTel is enabled*. The returned provider owns the background
    export buffer — call ``provider.shutdown()`` on graceful shutdown to flush it (see
    ``shutdown_otel``), or the last in-flight spans are lost.
    """
    global _provider
    if _provider is not None:
        return _provider

    provider = TracerProvider(resource=Resource.create({"service.name": service_name()}))
    base = (endpoint or otlp_endpoint()).rstrip("/")
    exporter = OTLPSpanExporter(endpoint=f"{base}/v1/traces", headers=dict(headers or {}))
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _provider = provider
    return provider


def shutdown_otel() -> None:
    """Flush and tear down the exporter buffer. Safe to call when OTel was never set up."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
        _provider = None


@contextmanager
def turn_span(ctx: Any) -> Iterator[Span]:
    """Wrap one agent turn in an ``agui.turn`` span, filled from ``ctx`` at the end.

    Identity attributes (conversation/tenant) are known up front; the model/usage attributes are
    only populated once the stream ends, so they are applied on exit — the ``ctx`` fields are live
    by then. The caller may mark the yielded span ERROR from its own error branch.

    A no-op (non-recording span) when OTel is not set up.
    """
    tracer = trace.get_tracer(_TRACER_NAME)
    with tracer.start_as_current_span("agui.turn") as span:
        _set(span, "conversation.id", getattr(ctx, "conversation_id", None))
        _set(span, "tenant.id", getattr(ctx, "tenant_id", None))
        # Langfuse groups a conversation's turns into one session via this attribute.
        _set(span, "langfuse.session.id", getattr(ctx, "conversation_id", None))
        # No langfuse.user.id: real user ids are deliberately kept out of the backend (the
        # "no PII in spans" design), and setting it to the tenant made Langfuse's per-"user"
        # analytics silently mean per-org. `tenant.id` above carries the org dimension honestly.
        try:
            yield span
        finally:
            _apply_usage(span, ctx)


def record_error(span: Span, exc: BaseException) -> None:
    """Mark the span failed with the exception TYPE only. No-op on a non-recording span.

    Deliberately no ``record_exception`` and no ``str(exc)``: both ship the raw message (and stack)
    off-box to the OTLP collector / Langfuse SaaS, and provider errors routinely quote request
    content (a 400 embedding a prompt excerpt, an httpx error embedding a URL). This is the one path
    that would breach the "no content in spans" design, to an *external* destination — so only the
    class name is recorded. The full exception is in the server log (``logger.exception``), which the
    trace backend does not need."""
    error_type = type(exc).__name__
    span.set_attribute("error.type", error_type)
    span.set_status(Status(StatusCode.ERROR, error_type))


def _apply_usage(span: Span, ctx: Any) -> None:
    """Map the finished turn's ``ctx`` onto GenAI semantic-convention attributes."""
    _set(span, "gen_ai.system", getattr(ctx, "provider", None))
    _set(span, "gen_ai.request.model", getattr(ctx, "model", None))
    _set(span, "gen_ai.response.model", getattr(ctx, "model", None))

    usage = getattr(ctx, "usage", None) or {}
    _set(span, "gen_ai.usage.input_tokens", usage.get("input_tokens"))
    _set(span, "gen_ai.usage.output_tokens", usage.get("output_tokens"))
    _set(span, "gen_ai.usage.total_tokens", usage.get("total_tokens"))
    _set(span, "gen_ai.usage.cached_tokens", usage.get("cached_tokens"))
    _set(span, "gen_ai.usage.tool_calls", usage.get("tool_calls"))
    _set(span, "gen_ai.usage.cost_usd", usage.get("total_cost_usd"))


def _set(span: Span, key: str, value: AttributeValue | None) -> None:
    """Set an attribute, skipping ``None`` (OTel rejects null attribute values)."""
    if value is not None:
        span.set_attribute(key, value)


def otel() -> Extension:
    """Configure the OpenTelemetry extension using the deployment environment."""
    from .extension import extension

    return extension()
