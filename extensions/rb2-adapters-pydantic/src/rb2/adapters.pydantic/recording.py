"""Bill a pydantic-ai model's calls to the running Ragbits turn under a purpose."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import RunContext
from rb2.core.usage import record_llm_calls

logger = logging.getLogger(__name__)


def llm_call_rows(
    responses: Sequence[ModelResponse], *, purpose: str | None = None, agent_id: str | None = None
) -> list[dict]:
    """One ``llm_calls`` row per ModelResponse (per model HTTP call), tagged with why it was made.

    ``purpose=None`` is the agent's own run. Products must not use ``"answer"``: analytics shows
    ``None`` under that name, so the two would merge.

    Cache-read semantics differ per provider: OpenAI counts cached reads *inside* input_tokens,
    Anthropic reports them separately. The common table uses billing semantics (input excludes cache
    reads), so the OpenAI case subtracts them.
    """
    calls: list[dict] = []
    for r in responses:
        u = r.usage
        cached = u.cache_read_tokens or None
        input_tokens = u.input_tokens or 0
        if (r.provider_name or "") == "openai" and cached:
            input_tokens -= cached
        calls.append(
            {
                "purpose": purpose,
                "agent_id": agent_id,
                "provider": r.provider_name,
                "model": r.model_name,
                "provider_response_id": r.provider_response_id,
                "at": r.timestamp.isoformat() if r.timestamp else None,
                "input_tokens": input_tokens,
                "output_tokens": u.output_tokens or 0,
                "cached_tokens": cached,
                "cache_write_tokens": u.cache_write_tokens or None,
                "raw": {
                    "input_tokens": u.input_tokens,
                    "output_tokens": u.output_tokens,
                    "cache_read_tokens": u.cache_read_tokens,
                    "cache_write_tokens": u.cache_write_tokens,
                },
            }
        )
    return calls


class RecordingModel(WrapperModel):
    """A model whose every request is billed to the running turn as ``purpose``.

    For a product's own model only (a title, memory, redaction): the adapter already records the
    agent's responses, so wrapping the agent's own model bills every call twice.

    A stream is recorded when its consumer exits, so its ``duration_ms`` runs until then, not until
    the last chunk. An aborted stream is recorded with whatever usage it had received: OpenAI sends
    usage in the last chunk, so an early abort can record 0 tokens.
    """

    def __init__(self, wrapped: Model | str, *, purpose: str, agent_id: str | None = None) -> None:
        super().__init__(wrapped)
        self.purpose = purpose
        self.agent_id = agent_id

    def _record(self, response: ModelResponse, started: float) -> None:
        rows = llm_call_rows([response], purpose=self.purpose, agent_id=self.agent_id)
        duration_ms = round((time.monotonic() - started) * 1000)
        record_llm_calls([row | {"duration_ms": duration_ms} for row in rows])

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        started = time.monotonic()
        response = await super().request(messages, model_settings, model_request_parameters)
        self._record(response, started)
        return response

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        started = time.monotonic()
        async with super().request_stream(messages, model_settings, model_request_parameters, run_context) as stream:
            try:
                yield stream
            finally:
                try:
                    self._record(stream.get(), started)
                except Exception:
                    logger.exception("could not record a streamed %s model call", self.purpose)
