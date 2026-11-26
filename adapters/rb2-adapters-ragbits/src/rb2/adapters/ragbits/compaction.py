"""Reactive context-window compaction for the ragbits v1 adapters.

The rule is the journal ADR's (ADR 0015): compaction is reactive, with one retry. When a
conversation outgrows the model's context window, the turn is not simply lost — the stored history
is folded into a summary so the *next* message fits, and the turn itself is retried once when that
is safe.

This is the simplest of the four implementations, because v1 memory is a `ChatFormat` list of plain
OpenAI-shaped message dicts: folding a prefix into a summary is list surgery, not SDK-specific
message reconstruction. The compacted history keeps the most recent messages verbatim (aligned to a
user-message boundary so a tool exchange is never split from its call) and replaces everything older
with one summary exchange.

Detection is deliberately narrow. v1 surfaces two different failures that mean "too long":
LiteLLM's wrapper around the provider's own rejection, and v1's own pre-flight
``_check_token_limits`` when the app configured ``max_prompt_tokens`` / ``max_total_tokens``. A
generic 400 is not one of them and must not trigger a rewrite of the user's history.
"""

from __future__ import annotations

import logging
from typing import Any

from ragbits.agents.exceptions import AgentMaxTokensExceededError, AgentNextPromptOverLimitError
from ragbits.core.llms.base import LLM, Usage
from ragbits.core.prompt.base import SimplePrompt

from .usage import llm_calls

logger = logging.getLogger("serve")

# One marker per provider wording, and LiteLLM passes the text through. Identical to the Pydantic
# adapter's `_MARKERS` on purpose — both adapters are model-agnostic, so both need every provider's
# wording — and the two are pinned equal by a test, because this comment on its own did not stop
# them drifting. ADR 0065 records why the set is widened per provider rather than narrowed.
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

_SUMMARIZER_INSTRUCTIONS = (
    "You maintain a running summary of a conversation between a user and an assistant. "
    "Fold the new portion into the summary: keep facts, decisions, names, numbers, and open "
    "questions; drop pleasantries and repetition. Answer with the updated summary only."
)

_SUMMARY_HEADER = "[Summary of the earlier conversation, compacted to fit the model's context window]"


class CompactionFailed(Exception):
    """The summarizer died partway through. ``usage`` is what was already spent.

    Carried on the exception rather than lost with it because :func:`compact_history` summarizes in
    windows: a failure on the third window does not refund the first two, and those tokens are as
    real as the ones a successful compaction spends. ``compaction_calls`` exists precisely so
    summarizer cost survives a turn that fails — an unattributed cost is a cost someone pays and
    nobody can see.
    """

    def __init__(self, usage: Usage) -> None:
        super().__init__("compaction failed partway through")
        self.usage = usage


def is_context_limit_error(exc: BaseException) -> bool:
    """True only when the run failed because the conversation no longer fits.

    v1's own budget errors count: an app that set ``max_prompt_tokens`` is describing the same
    condition the provider would report a few tokens later, and the rescue is identical.
    """
    if isinstance(exc, AgentMaxTokensExceededError | AgentNextPromptOverLimitError):
        return True
    return is_context_limit_message(str(exc))


def is_context_limit_message(text: str) -> bool:
    """The message-shaped variant, for paths that only see a rendered error string."""
    lowered = text.lower()
    return any(marker in lowered for marker in _MARKERS)


def _render(messages: list[dict], cap: int = 2000) -> str:
    """The old portion as plain text for the summarizer, each message capped so one huge tool
    result cannot blow the summarization call's own context."""
    lines = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            # A multimodal message (an upload): summarize what it was, not its bytes.
            text = f"[{len(content)} attachment(s)]"
        else:
            text = str(content or "")
        lines.append(f"{message.get('role', 'user')}: {text[:cap]}")
    return "\n".join(lines)


async def _summarize(llm: LLM, prompt: SimplePrompt) -> tuple[str, Usage]:
    """One summarization call, over the same LLM entry point ``Agent`` itself uses.

    Deliberately ``generate_streaming`` and not ``generate_with_metadata``: the latter is a path v1
    agents never take, and its implementation divides by a ``throughput`` figure that only some
    ``LLM`` subclasses report — a rescue that raises ``ZeroDivisionError`` would kill the very turn
    it exists to save. ``LLMResultStreaming`` accumulates ``.usage`` and exposes the run's terminal
    ``LLMResponseWithMetadata`` as ``.metadata`` once drained.

    The summary is read off ``.metadata.content`` rather than the concatenated chunks because
    ``Reasoning`` subclasses ``str``: joining the stream would fold the model's private thinking
    into the summary the user's next turn is answered from.
    """
    stream = llm.generate_streaming(prompt)
    async for _ in stream:
        pass
    metadata = getattr(stream, "metadata", None)
    return str(getattr(metadata, "content", "") or ""), stream.usage


def _tail_start(history: list[dict], keep_tail: int) -> int:
    """Where the verbatim tail begins — walked back to a user message so no tool exchange is split
    from the call that produced it."""
    start = max(0, len(history) - keep_tail)
    while start > 0 and history[start].get("role") != "user":
        start -= 1
    return start


async def compact_history(
    history: list[dict],
    llm: LLM,
    keep_tail: int = 6,
    chunk_size: int = 40,
) -> tuple[list[dict], Usage]:
    """The stored history with everything before the recent tail folded into one summary exchange,
    plus the summarizer's own usage so the caller can bill it.

    The old portion is summarized in ``chunk_size``-message windows carrying the summary forward:
    the failing turn just proved the whole history does **not** fit in one request, so a single-shot
    "summarize all of this" call would die on the same limit. A leading system message is kept
    verbatim — it is the agent's instructions, not conversation, and summarizing it away would
    change the agent's behaviour rather than shorten its history.

    Returns the history unchanged (and empty usage) when there is nothing before the tail to fold.

    Raises :class:`CompactionFailed` — carrying the spend of the windows that already succeeded —
    when the summarizer fails partway.
    """
    system = history[:1] if history and history[0].get("role") == "system" else []
    body = history[len(system) :]

    start = _tail_start(body, keep_tail)
    head, tail = body[:start], body[start:]
    if not head:
        return history, Usage()

    summary = ""
    usage = Usage()
    for i in range(0, len(head), chunk_size):
        window = head[i : i + chunk_size]
        prompt = SimplePrompt(
            [
                {"role": "system", "content": _SUMMARIZER_INSTRUCTIONS},
                {
                    "role": "user",
                    "content": (
                        f"Current running summary:\n{summary or '(empty — this is the first portion)'}\n\n"
                        f"New portion of the conversation:\n{_render(window)}"
                    ),
                },
            ]
        )
        try:
            summary, window_usage = await _summarize(llm, prompt)
        except Exception as exc:
            # Every window before this one was paid for. Hand that spend to the caller instead of
            # letting it vanish with the traceback — see `CompactionFailed`.
            raise CompactionFailed(usage) from exc
        usage += window_usage

    logger.info(
        "compacted %d messages into a summary, kept %d verbatim (summarizer spend: %d in / %d out tokens)",
        len(head),
        len(tail),
        usage.prompt_tokens,
        usage.completion_tokens,
    )
    return (
        [
            *system,
            {"role": "user", "content": f"{_SUMMARY_HEADER}\n{summary}"},
            {"role": "assistant", "content": "Understood — continuing from that summary."},
            *tail,
        ],
        usage,
    )


def trim_history(history: list[dict], keep_tail: int = 6) -> list[dict]:
    """The summarizer-free rescue: keep the system message and the recent tail, drop the rest.

    Used where no LLM is in reach — a registered agent function owns its model, and this adapter
    never sees it. Lossier than :func:`compact_history` and honest about it: the point is that the
    user's *next* message fits, which a shortened history achieves either way. A note in the
    dropped position tells the model (and anyone reading the journal) that history was cut.
    """
    system = history[:1] if history and history[0].get("role") == "system" else []
    body = history[len(system) :]
    start = _tail_start(body, keep_tail)
    if start == 0:
        return history
    return [
        *system,
        {"role": "user", "content": f"{_SUMMARY_HEADER}\n[{start} earlier message(s) dropped to fit.]"},
        {"role": "assistant", "content": "Understood — continuing from there."},
        *body[start:],
    ]


def compaction_calls(usage: Usage) -> list[dict[str, Any]]:
    """The summarizer's spend as ``llm_calls`` rows tagged ``agent_id="compaction"``.

    Compaction fires exactly when a turn is about to fail, and ``llm_calls`` is the one usage
    channel the serve layer still writes on an error turn — routing the summarizer through it is
    what keeps its cost attributable even when the turn never recovers.
    """
    return [call | {"agent_id": "compaction", "purpose": "compaction"} for call in llm_calls(usage)]
