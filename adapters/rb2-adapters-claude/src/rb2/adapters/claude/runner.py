"""Claude Agent SDK runner (async).

One turn = call ``query()`` (resuming the SDK-native session if we have one), collect the yielded
Assistant/User/Result messages, and persist them plus the per-turn usage/cost from the authoritative
``ResultMessage``. The SDK does not echo our input prompt back in the stream, so we synthesize the user
row ourselves. Continuation is by ``options.resume=<session_id>`` (stored on the conversation), not by
replaying a history list — that is the SDK's supported mechanism.
"""

from __future__ import annotations

import base64
import logging
import time
from dataclasses import asdict

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    UserMessage,
    query,
)
from rb2.adapter import BlobStore, ClaudeAgentStore, RunFailure, TurnResult, error_summary, sdk_version
from rb2.adapter.demo import CLAUDE_SYSTEM_PROMPT, claude_agent_model

SDK_VERSION = sdk_version("claude-agent-sdk")

logger = logging.getLogger("history")


def _role(message: object) -> str:
    return type(message).__name__.replace("Message", "").lower()  # AssistantMessage -> "assistant"


def _usage_dict(result: ResultMessage, session_id: str) -> dict:
    u = result.usage or {}
    return {
        "input_tokens": u.get("input_tokens", 0) or 0,
        "output_tokens": u.get("output_tokens", 0) or 0,
        "total_tokens": (u.get("input_tokens", 0) or 0) + (u.get("output_tokens", 0) or 0),
        "cached_tokens": u.get("cache_read_input_tokens"),
        "cache_creation_input_tokens": u.get("cache_creation_input_tokens"),
        "total_cost_usd": result.total_cost_usd,
        "duration_ms": result.duration_ms,
        "num_turns": result.num_turns,
        "session_id": session_id,
        "model_usage": result.model_usage,
    }


def _mu_get(mu: dict, *keys: str):
    """Read a model_usage field tolerating both snake_case and camelCase (varies by CLI version)."""
    for key in keys:
        if mu.get(key) is not None:
            return mu[key]
    return None


def _llm_calls(result: ResultMessage, fallback_model: str) -> list[dict]:
    """Normalised usage rows from ResultMessage.model_usage, for ``llm_calls``.

    The Claude Agent SDK aggregates usage per (turn, model) — not per HTTP request — so this is the
    finest grain available here. Anthropic already reports input excluding cache reads, so no
    subtraction is needed. Falls back to one row from the turn-level usage when model_usage is absent.
    """
    calls: list[dict] = []
    for model_name, mu in (result.model_usage or {}).items():
        if not isinstance(mu, dict):
            continue
        calls.append(
            {
                "provider": "anthropic",
                "model": model_name,
                "input_tokens": _mu_get(mu, "input_tokens", "inputTokens") or 0,
                "output_tokens": _mu_get(mu, "output_tokens", "outputTokens") or 0,
                "cached_tokens": _mu_get(mu, "cache_read_input_tokens", "cacheReadInputTokens"),
                "cache_write_tokens": _mu_get(mu, "cache_creation_input_tokens", "cacheCreationInputTokens"),
                "raw": mu,
            }
        )
    if not calls and result.usage:
        u = result.usage
        calls.append(
            {
                "provider": "anthropic",
                "model": fallback_model,
                "input_tokens": u.get("input_tokens", 0) or 0,
                "output_tokens": u.get("output_tokens", 0) or 0,
                "cached_tokens": u.get("cache_read_input_tokens"),
                "cache_write_tokens": u.get("cache_creation_input_tokens"),
                "raw": u,
            }
        )
    return calls


def _check_result(result: ResultMessage) -> None:
    # Provider details can contain private inputs. Expose a stable, safe failure.
    if result.is_error:
        raise RunFailure("Claude could not complete the run.", code="claude.run_failed")


def _record_failed_turn(
    store: ClaudeAgentStore,
    tenant_id: str,
    conversation_id: str,
    model: str,
    exc: Exception,
    latency_ms: int,
    result: ResultMessage | None = None,
) -> None:
    """Best-effort error-turn record (usage row with status='error' + conversation status)."""
    try:
        with store.turn(tenant_id, conversation_id):
            turn_index = store.next_turn_index(tenant_id, conversation_id)
            usage = _usage_dict(result, result.session_id) if result else {}
            if result:
                store.append_llm_calls(tenant_id, conversation_id, turn_index, _llm_calls(result, model))
            store.append_usage(
                tenant_id,
                conversation_id,
                turn_index,
                model,
                {**usage, "status": "error", "error": error_summary(exc), "latency_ms": latency_ms},
            )
        store.set_status(tenant_id, conversation_id, "error")
    except Exception:  # noqa: BLE001 - never mask the original SDK error
        # Swallowed on purpose (the caller re-raises the SDK error), but never silently: a failed
        # error-turn record is usually the same DB outage, and the operator must be able to see
        # that error accounting is missing for this conversation.
        logger.exception("failed to record the error turn (conversation=%s)", conversation_id)


def _prompt_arg(prompt: str, image: tuple[bytes, str] | None):
    """Text prompt -> str; image prompt -> a streaming-mode async generator of one user message."""
    if image is None:
        return prompt
    data, media_type = image
    b64 = base64.b64encode(data).decode()

    async def _gen():
        yield {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}},
                ],
            },
        }

    return _gen()


def _user_record(
    prompt: str, image: tuple[bytes, str] | None, session_id: str, blobs: BlobStore | None, tenant_id: str
) -> dict:
    """Synthesize the user row for the prompt (the SDK stream never yields our input)."""
    if image is None:
        content: object = prompt
    else:
        data, media_type = image
        ref = blobs.put(data, media_type, tenant_id=tenant_id) if blobs is not None else "<inline>"
        content = [
            {"type": "text", "text": prompt},
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": ref}},
        ]
    return {"role": "user", "raw": {"content": content, "session_id": session_id}}


def _count_tool_uses(streamed: list[dict]) -> int:
    """Count ToolUseBlocks across the turn's assistant messages (asdict shape: {id, name, input})."""
    return sum(
        1
        for record in streamed
        if record["role"] == "assistant"
        for block in (record["raw"].get("content") or [])
        if isinstance(block, dict) and "name" in block and "input" in block
    )


async def ask(
    store: ClaudeAgentStore,
    tenant_id: str,
    conversation_id: str,
    prompt: str,
    *,
    blobs: BlobStore | None = None,
    image: tuple[bytes, str] | None = None,
    model: str | None = None,
    user_id: str | None = None,
    agent_id: str | None = None,
    metadata: dict | None = None,
) -> TurnResult:
    model = model or claude_agent_model()
    store.ensure_conversation(tenant_id, conversation_id, user_id=user_id, agent_id=agent_id, metadata=metadata)
    resume_id = store.get_provider_session_id(tenant_id, conversation_id)

    options = ClaudeAgentOptions(
        model=model,
        system_prompt=CLAUDE_SYSTEM_PROMPT,
        allowed_tools=[],
        max_turns=1,
        permission_mode="bypassPermissions",
        resume=resume_id or None,
    )

    streamed: list[dict] = []
    result: ResultMessage | None = None
    started = time.perf_counter()
    try:
        async for message in query(prompt=_prompt_arg(prompt, image), options=options):
            if isinstance(message, AssistantMessage | UserMessage):
                streamed.append({"role": _role(message), "raw": asdict(message)})
            elif isinstance(message, ResultMessage):
                result = message
                streamed.append({"role": "result", "raw": asdict(message)})
            # SystemMessage (init / thinking_tokens) and stream events are intentionally not persisted.
        if result is None:
            raise RuntimeError("Claude Agent SDK produced no ResultMessage for this turn")
        _check_result(result)
    except Exception as exc:
        # Failed turns are recorded (error rate is a metric); no messages are written, so a retry
        # resumes the session unchanged.
        _record_failed_turn(
            store, tenant_id, conversation_id, model, exc, int((time.perf_counter() - started) * 1000), result
        )
        raise
    latency_ms = int((time.perf_counter() - started) * 1000)

    session_id = result.session_id
    model_used = next(
        (r["raw"].get("model") for r in streamed if r["role"] == "assistant" and r["raw"].get("model")),
        model,
    )

    records = [_user_record(prompt, image, session_id, blobs, tenant_id), *streamed]
    usage = _usage_dict(result, session_id)
    usage["tool_calls"] = _count_tool_uses(streamed)
    usage["latency_ms"] = latency_ms

    # One transaction per turn: messages + per-turn usage + per-call usage + session id commit
    # together, and the conversation row lock serialises concurrent turns.
    with store.turn(tenant_id, conversation_id):
        turn_index = store.next_turn_index(tenant_id, conversation_id)
        # Tag every row of this turn with the handling agent; subagent linkage stays available via
        # each row's parent_tool_use_id.
        store.append_messages(
            tenant_id, conversation_id, turn_index, records, [agent_id] * len(records), sdk_version=SDK_VERSION
        )
        store.append_usage(tenant_id, conversation_id, turn_index, model_used, usage)
        store.append_llm_calls(tenant_id, conversation_id, turn_index, _llm_calls(result, model_used))
        store.set_provider_session_id(tenant_id, conversation_id, session_id)

    return TurnResult(
        sdk="claude_agent",
        conversation_id=conversation_id,
        turn_index=turn_index,
        output=result.result or "",
        input_tokens=usage["input_tokens"],
        output_tokens=usage["output_tokens"],
    )
