"""Reactive context-window compaction for the OpenAI Agents adapters (issue #34).

The rule is the journal ADR's (ADR 0015): compaction is reactive, with one retry.

The Responses API ships server-side compaction (``client.responses.compact``): OpenAI folds the
old items into a single ``compaction`` summary item and returns the replacement item list, so the
framework never writes its own summarizer. The adapters call it once, reactively, when a run dies
on the provider's context-length rejection — see ``OpenAIAgentAdapter._stream``.

Detection is deliberately narrow: only the provider's own context-length rejection triggers a
compaction, never a generic 400 — "compacting" a conversation that failed for another reason would
silently rewrite its memory without helping.

``_MARKERS`` here is deliberately shorter than the model-agnostic adapters' list and is excluded
from the test that pins those two equal: ``is_context_limit_error`` gates on
``openai.BadRequestError`` before reading any text, so this adapter only ever sees OpenAI's own
phrasing and has no reason to carry Anthropic's, Bedrock's or Google's. See ADR 0065.
"""

from __future__ import annotations

import logging
from typing import Any

# The SDK's own output normalisation (dict coercion, replay-unsafe user-message content, orphaned
# assistant ids) — reused so a compacted list is replayable exactly like the SDK's session variant.
from agents.memory.openai_responses_compaction_session import (
    _normalize_compaction_output_items,
    _strip_orphaned_assistant_ids,
)

from openai import AsyncOpenAI, BadRequestError

logger = logging.getLogger("serve")

_MARKERS = ("context_length_exceeded", "context window", "context length", "maximum context")


def is_context_limit_error(exc: BaseException) -> bool:
    """True only for the provider's context-window rejection (a 400 whose code/message says so)."""
    if not isinstance(exc, BadRequestError):
        return False
    if getattr(exc, "code", None) == "context_length_exceeded":
        return True
    text = f"{exc} {exc.body}".lower()
    return any(marker in text for marker in _MARKERS)


async def compact_input_items(items: list[dict], model: str, client: AsyncOpenAI | None = None) -> list[Any]:
    """The stored input-item list, compacted by the Responses API into a replayable replacement.

    OpenAI does the summarising server-side (a ``compaction`` item + the retained recent items);
    the result is normalised with the SDK's own helpers and is directly usable both as the next
    run's input and as the conversation's new memory (journaled per turn). Requires an OpenAI model — the same
    constraint the SDK's ``OpenAIResponsesCompactionSession`` carries.
    """
    client = client or AsyncOpenAI()
    compacted = await client.responses.compact(model=model, input=items)
    # Server-side compaction is a real (billable) model call whose spend is not recorded in
    # llm_calls/turns; log its token counts when the Responses API returns them so the cost is at
    # least visible (best-effort — the field may be absent depending on the SDK/response shape).
    usage = getattr(compacted, "usage", None)
    if usage is not None:
        logger.info(
            "openai server-side compaction spend: %s in / %s out tokens",
            getattr(usage, "input_tokens", "?"),
            getattr(usage, "output_tokens", "?"),
        )
    return _strip_orphaned_assistant_ids(_normalize_compaction_output_items(list(compacted.output or [])))
