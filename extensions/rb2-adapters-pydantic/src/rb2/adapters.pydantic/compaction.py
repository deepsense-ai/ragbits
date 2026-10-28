"""Reactive context-window compaction for the Pydantic AI adapters (issue #34).

The rule is the journal ADR's (ADR 0015): compaction is reactive, with one retry.

Unlike OpenAI (server-side ``responses.compact``) and Claude (built-in autocompact), Pydantic AI
ships only the *hook* for history processing — the summary itself is a model call someone must
define. The default here uses the agent's own model (zero extra configuration; override with
``PydanticAgentAdapter.compaction_model``), folding the old history into a running summary in
bounded chunks: the failing turn just proved the full history does NOT fit in one request, so a
single-shot "summarize all of this" call would die on the same context limit.

The compacted history keeps the most recent messages verbatim (aligned to a user-turn boundary so
no tool exchange is split) and replaces everything older with one summary exchange. Detection is
deliberately narrow — only the provider's context-length rejection, never a generic 400 — and is
typed-first: see :func:`is_context_limit` and ADR 0065.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from rb2.core.adapter import RunFailure

logger = logging.getLogger("serve")

# One marker per provider wording. Every provider rides an HTTP 400 and words the rejection its own
# way, so the set is widened to cover a provider rather than narrowed to shrink false positives —
# the two costs are asymmetric, and ADR 0065 records why.
#
# Identical to the ragbits adapter's list, and asserted so by
# `tests/test_ragbits_compaction.py::test_the_model_agnostic_adapters_agree_on_what_an_overflow_is`
# — a comment alone did not hold them together, and the two silently disagreed about
# "too many tokens" until that test existed. Both adapters are model-agnostic (Pydantic AI and
# LiteLLM each drive every provider), so both need every provider's wording. The OpenAI adapter's
# list is deliberately shorter: it gates on `openai.BadRequestError` first, so it only ever reads
# OpenAI's own phrasing.
_MARKERS = (
    "context_length_exceeded",  # OpenAI / Azure OpenAI (an error code, not prose)
    "prompt is too long",  # Anthropic
    "context window",
    "context length",  # OpenAI: "This model's maximum context length is 8192 tokens"
    "maximum context",
    "too many tokens",  # Mistral, Cohere
    "input is too long",  # Bedrock: "Input is too long for requested model"
    "context limit",  # Bedrock: "input length and `max_tokens` exceed context limit"
    "exceeds the maximum number of tokens",  # Google: "The input token count (N) exceeds ..."
)


class CompactionFailed(Exception):
    """The summarizer died partway through. ``responses`` is what was already spent.

    Carried on the exception rather than lost with it because :func:`compact_history` summarizes in
    windows: a failure on the third does not refund the first two. The ragbits adapter's copy of this
    module carries ``Usage`` for the same reason — the payload differs, the rule does not.
    """

    def __init__(self, responses: list[ModelResponse]) -> None:
        super().__init__("compaction failed partway through")
        self.responses = responses


_SUMMARIZER_INSTRUCTIONS = (
    "You maintain a running summary of a conversation between a user and an assistant. "
    "Fold the new portion into the summary: keep facts, decisions, names, numbers, and open "
    "questions; drop pleasantries and repetition. Answer with the updated summary only."
)

_SUMMARY_HEADER = "[Summary of the earlier conversation, compacted to fit the model's context window]"


def is_context_limit_error(exc: BaseException) -> bool:
    """True only for the provider's context-window rejection (a 400 whose body/message says so)."""
    if not isinstance(exc, ModelHTTPError) or exc.status_code != 400:
        return False
    return is_context_limit_message(f"{exc} {exc.body}")


def is_context_limit_message(text: str) -> bool:
    """The text-only variant, for a failure that never arrived as a :class:`ModelHTTPError`.

    Weaker than :func:`is_context_limit_error` by exactly one gate — it has no status code to check
    — so it is the fallback half of :func:`is_context_limit`, never the whole decision.
    """
    lowered = text.lower()
    return any(marker in lowered for marker in _MARKERS)


def is_context_limit(exc: BaseException | None, message: str) -> bool:
    """The rescue's decision: did this turn die because the conversation no longer fits?

    The typed check wins whenever it can classify. A :class:`ModelHTTPError` carries the status
    code, so a 429 or a 500 that merely *mentions* a context phrase is not an overflow and must not
    rewrite the user's stored history — the substring path alone cannot tell those apart.

    ``exc`` is ``None`` for a failure the SDK flattened before the adapter could keep it, and is
    some other exception type when consumer code wrapped the provider's error in its own; both fall
    back to the message text, which is all that is left to go on. See ADR 0065. A ``RunFailure`` is
    the application's own verdict, never an overflow, whatever its message says.
    """
    if isinstance(exc, RunFailure):
        return False
    if isinstance(exc, ModelHTTPError):
        return is_context_limit_error(exc)
    return is_context_limit_message(message)


def _part_text(part: Any, cap: int) -> str | None:
    """A part's displayable text for the summarizer, capped so one huge tool result cannot blow
    the summarization call's own context."""
    if isinstance(part, UserPromptPart):
        content = part.content if isinstance(part.content, str) else str(part.content)
        return f"user: {content[:cap]}"
    if isinstance(part, TextPart):
        return f"assistant: {part.content[:cap]}"
    if isinstance(part, ToolReturnPart):
        return f"tool {part.tool_name} returned: {str(part.content)[:cap]}"
    return None


def _render(messages: list[ModelMessage], cap: int = 2000) -> str:
    lines = [text for message in messages for part in message.parts if (text := _part_text(part, cap))]
    return "\n".join(lines)


def _is_user_turn_boundary(message: ModelMessage) -> bool:
    """A request that opens a user turn — safe to start the verbatim tail at. A request carrying a
    tool return is NOT a boundary: starting the tail there would orphan the return from its call."""
    return (
        isinstance(message, ModelRequest)
        and any(isinstance(part, UserPromptPart) for part in message.parts)
        and not any(isinstance(part, ToolReturnPart) for part in message.parts)
    )


def _tail_start(history: list[ModelMessage], keep_tail: int) -> int:
    start = max(0, len(history) - keep_tail)
    while start > 0 and not _is_user_turn_boundary(history[start]):
        start -= 1
    return start


async def compact_history(
    history: list[ModelMessage],
    model: Any,
    keep_tail: int = 6,
    chunk_size: int = 40,
) -> tuple[list[ModelMessage], list[ModelResponse]]:
    """The stored history with everything before the recent tail folded into one summary exchange,
    plus the summarizer's own responses so the caller can bill them.

    ``model`` is whatever ``pydantic_ai.Agent`` accepts (name string or Model instance) — the
    adapters pass the served agent's own model unless the consumer overrides it. The old portion is
    summarized in ``chunk_size``-message windows carrying the summary forward, so every
    summarization request stays bounded regardless of how long the conversation got. Returns the
    history unchanged (and no responses) when there is nothing before the tail to fold.

    The second element is every ``ModelResponse`` the summarizer produced — one per window, each
    carrying its own usage. Compaction is a real, billable call, so the adapters turn these into
    ``llm_calls`` rows tagged ``agent_id="compaction"``; without that the spend is invisible to
    ``v_cost`` exactly on the longest conversations, which are the ones that trigger compaction.
    """
    start = _tail_start(history, keep_tail)
    head, tail = history[:start], history[start:]
    if not head:
        return history, []

    try:
        summarizer: Agent[None, str] = Agent(model, instructions=_SUMMARIZER_INSTRUCTIONS)
    except Exception as exc:
        # A model the SDK cannot resolve (a bare name with no provider prefix, say) is a summarizer
        # that is unavailable, not a crash of the turn.
        raise CompactionFailed([]) from exc
    summary = ""
    responses: list[ModelResponse] = []
    for i in range(0, len(head), chunk_size):
        window = head[i : i + chunk_size]
        prompt = (
            f"Current running summary:\n{summary or '(empty — this is the first portion)'}\n\n"
            f"New portion of the conversation:\n{_render(window)}"
        )
        try:
            result = await summarizer.run(prompt)
        except Exception as exc:
            # Every window before this one was paid for. Hand that spend to the caller instead of
            # letting it vanish with the traceback — see `CompactionFailed`.
            raise CompactionFailed(responses) from exc
        summary = result.output
        # Each window's response carries its own usage; handing them back (rather than a token
        # total) lets the caller reuse the runner's normalisation — provider, model, and the
        # cache-read/write split all survive into the llm_calls row.
        responses.extend(m for m in result.new_messages() if isinstance(m, ModelResponse))
    input_tokens = sum(r.usage.input_tokens or 0 for r in responses)
    output_tokens = sum(r.usage.output_tokens or 0 for r in responses)
    logger.info(
        "compacted %d messages into a summary, kept %d verbatim (summarizer spend: %d in / %d out tokens)",
        len(head),
        len(tail),
        input_tokens,
        output_tokens,
    )

    compacted: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart(content=f"{_SUMMARY_HEADER}\n{summary}")]),
        ModelResponse(parts=[TextPart(content="Understood — continuing from that summary.")]),
        *tail,
    ]
    return compacted, responses
