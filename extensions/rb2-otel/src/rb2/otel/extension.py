"""The serve extension: how installing ``rb2-otel`` turns observability on.

Declared under the ``rb2.extensions`` entry-point group, so ``build_fastapi_app`` discovers it
whenever the distribution is installed. The lifespan owns exporter setup/flush (Langfuse when its
key pair is configured, plain OTLP otherwise — only when ``OTEL_ENABLED`` is set); the turn hooks
wrap every agent turn in an ``agui.turn`` span and mark it failed on a raised run. When
``OTEL_ENABLED`` is off the tracer hands out non-recording spans, so the hooks stay no-ops.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from rb2.core.extension import Extension
from rb2.core.hooks import TurnHooks

from . import record_error, setup_otel, shutdown_otel, turn_span
from .config import otel_enabled, otlp_endpoint
from .langfuse import langfuse_configured, setup_langfuse

logger = logging.getLogger(__name__)

_EXTRAS_KEY = "otel"  # ctx.extras slot holding the live turn span


class _OtelTurnHooks(TurnHooks):
    @contextmanager
    def turn_scope(self, ctx: Any) -> Iterator[None]:
        with turn_span(ctx) as span:
            ctx.extras[_EXTRAS_KEY] = span
            try:
                yield
            finally:
                ctx.extras.pop(_EXTRAS_KEY, None)

    def on_turn_error(self, ctx: Any, exc: BaseException) -> None:
        span = ctx.extras.get(_EXTRAS_KEY)
        if span is not None:
            record_error(span, exc)


@asynccontextmanager
async def _lifespan(app: Any) -> AsyncIterator[None]:
    if otel_enabled():
        if langfuse_configured():
            setup_langfuse()
            logger.info("OTel enabled — exporting agui.turn spans to Langfuse")
        else:
            setup_otel()
            logger.info("OTel enabled — exporting agui.turn spans to OTLP collector at %s", otlp_endpoint())
    try:
        yield
    finally:
        shutdown_otel()  # flush the span buffer on graceful shutdown; no-op when never set up


def extension() -> Extension:
    return Extension(id="otel", hooks=_OtelTurnHooks(), lifespan=_lifespan)
