"""Pydantic AI runner.

One turn = load prior ModelMessages from the store, rehydrate blob refs to bytes, run the agent, then
append the new messages (blob-dehydrated) + per-turn usage. Continuation is provider-agnostic via
``message_history=`` and works across a provider switch, since the message format is shared.
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace

from pydantic_ai import Agent, ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    AudioUrl,
    BinaryContent,
    DocumentUrl,
    ImageUrl,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    UserPromptPart,
    VideoUrl,
)
from pydantic_core import to_jsonable_python
from rb2.history.blobs import BlobStore, is_blob_ref
from rb2.history.config import pydantic_ai_model
from rb2.history.runners._common import SYSTEM_PROMPT, TurnResult, error_summary, get_weather, sdk_version
from rb2.history.stores.pydantic_store import PydanticAIStore

SDK_VERSION = sdk_version("pydantic-ai", "pydantic-ai-slim")

logger = logging.getLogger("history")

_FILE_URL_TYPES = (ImageUrl, AudioUrl, VideoUrl, DocumentUrl)
_URL_TYPE_BY_FAMILY = {"image": ImageUrl, "audio": AudioUrl, "video": VideoUrl}


def _ref_part(ref: str, media_type: str):
    url_type = _URL_TYPE_BY_FAMILY.get(media_type.split("/", 1)[0], DocumentUrl)
    return url_type(url=ref, media_type=media_type)


def _dehydrate(messages: list[ModelMessage], blobs: BlobStore, tenant_id: str) -> list[ModelMessage]:
    """bytes -> ref: replace inline BinaryContent in user prompts with a blob:// reference."""
    out: list[ModelMessage] = []
    for m in messages:
        if not isinstance(m, ModelRequest):
            out.append(m)
            continue
        new_parts = []
        for p in m.parts:
            if isinstance(p, UserPromptPart) and not isinstance(p.content, str):
                items = [
                    _ref_part(blobs.put(item.data, item.media_type, tenant_id=tenant_id), item.media_type)
                    if isinstance(item, BinaryContent)
                    else item
                    for item in p.content
                ]
                new_parts.append(replace(p, content=items))
            else:
                new_parts.append(p)
        out.append(replace(m, parts=new_parts))
    return out


def _hydrate(messages: list[ModelMessage], blobs: BlobStore, tenant_id: str) -> list[ModelMessage]:
    """ref -> bytes: swap blob:// references back to BinaryContent so the provider receives real files."""
    out: list[ModelMessage] = []
    for m in messages:
        if not isinstance(m, ModelRequest):
            out.append(m)
            continue
        new_parts = []
        for p in m.parts:
            if isinstance(p, UserPromptPart) and not isinstance(p.content, str):
                items = []
                for item in p.content:
                    if isinstance(item, _FILE_URL_TYPES) and is_blob_ref(item.url):
                        data, media_type = blobs.get(item.url, tenant_id=tenant_id)
                        items.append(BinaryContent(data=data, media_type=media_type))
                    else:
                        items.append(item)
                new_parts.append(replace(p, content=items))
            else:
                new_parts.append(p)
        out.append(replace(m, parts=new_parts))
    return out


def _llm_calls(responses: list[ModelResponse]) -> list[dict]:
    """One normalised usage dict per ModelResponse (per model HTTP call), for ``llm_calls``.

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
                "provider": r.provider_name,
                "model": r.model_name,
                "provider_response_id": r.provider_response_id,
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


def _record_failed_turn(
    store: PydanticAIStore, tenant_id: str, conversation_id: str, model: str, exc: Exception, latency_ms: int
) -> None:
    """Best-effort error-turn record (usage row with status='error' + conversation status)."""
    provider = model.split(":", 1)[0] if ":" in model else ""
    try:
        with store.turn(tenant_id, conversation_id):
            turn_index = store.next_turn_index(tenant_id, conversation_id)
            store.append_usage(
                tenant_id,
                conversation_id,
                turn_index,
                provider,
                model,
                {"status": "error", "error": error_summary(exc), "latency_ms": latency_ms},
            )
        store.set_status(tenant_id, conversation_id, "error")
    except Exception:  # noqa: BLE001 - never mask the original SDK error
        # Swallowed on purpose (the caller re-raises the SDK error), but never silently: a failed
        # error-turn record is usually the same DB outage, and the operator must be able to see
        # that error accounting is missing for this conversation.
        logger.exception("failed to record the error turn (conversation=%s)", conversation_id)


def _usage_dict(usage) -> dict:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "requests": usage.requests,
        "tool_calls": usage.tool_calls,
    }


def ask(
    store: PydanticAIStore,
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
    model = model or pydantic_ai_model()
    store.ensure_conversation(tenant_id, conversation_id, user_id=user_id, agent_id=agent_id, metadata=metadata)

    raw_history = store.load_messages(tenant_id, conversation_id)
    history = ModelMessagesTypeAdapter.validate_python(raw_history)
    if blobs is not None:
        history = _hydrate(history, blobs, tenant_id)

    user_prompt: str | list = prompt
    if image is not None:
        data, media_type = image
        user_prompt = [prompt, BinaryContent(data=data, media_type=media_type)]

    agent = Agent(model, instructions=SYSTEM_PROMPT, tools=[get_weather])
    started = time.perf_counter()
    try:
        res = agent.run_sync(user_prompt, message_history=history)
    except Exception as exc:
        # Failed turns are recorded (error rate is a metric); no messages are written, so a retry
        # replays unchanged history.
        _record_failed_turn(store, tenant_id, conversation_id, model, exc, int((time.perf_counter() - started) * 1000))
        raise
    latency_ms = int((time.perf_counter() - started) * 1000)

    new_messages = res.new_messages()
    responses = [m for m in new_messages if isinstance(m, ModelResponse)]
    provider = responses[-1].provider_name if responses else None
    model_used = responses[-1].model_name if responses else model

    persisted = _dehydrate(new_messages, blobs, tenant_id) if blobs is not None else new_messages
    payloads = [to_jsonable_python(m) for m in persisted]

    usage = _usage_dict(res.usage)
    usage["latency_ms"] = latency_ms

    # One transaction per turn: messages + per-turn usage + per-call usage commit together, and the
    # conversation row lock serialises concurrent turns (seq/turn_index allocation is race-free).
    with store.turn(tenant_id, conversation_id):
        turn_index = store.next_turn_index(tenant_id, conversation_id)
        # Pydantic AI runs a single agent per turn, so every row of this turn is tagged with it.
        store.append_messages(
            tenant_id, conversation_id, turn_index, payloads, [agent_id] * len(payloads), sdk_version=SDK_VERSION
        )
        store.append_usage(tenant_id, conversation_id, turn_index, provider or "", model_used, usage)
        store.append_llm_calls(tenant_id, conversation_id, turn_index, _llm_calls(responses))

    return TurnResult(
        sdk="pydantic_ai",
        conversation_id=conversation_id,
        turn_index=turn_index,
        output=str(res.output),
        input_tokens=usage["input_tokens"],
        output_tokens=usage["output_tokens"],
    )
