"""OpenAI Agents SDK runner.

One turn = load prior items from the store, hydrate any blob refs, run the agent, then append the new
user item + all newly produced items and the per-turn usage. Continuation is provider-agnostic: the
stored item list is fed straight back into ``Runner.run``.
"""

from __future__ import annotations

import logging
import time
from typing import cast

from agents import Agent, Runner, TResponseInputItem, function_tool
from rb2.adapter import (
    BlobStore,
    OpenAIAgentsStore,
    TurnResult,
    error_summary,
    is_blob_ref,
    parse_data_uri,
    sdk_version,
    to_data_uri,
)
from rb2.adapter.demo import SYSTEM_PROMPT, get_weather, openai_agents_model

SDK_VERSION = sdk_version("openai-agents")

logger = logging.getLogger("history")


@function_tool
def _get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return get_weather(city)


def _build_agent(model: str, name: str = "Assistant") -> Agent:
    # The agent's name is what RunItem.agent.name reports, so naming it after the logical agent_id makes
    # per-message attribution line up with the conversation's agent_id (and with handoff targets).
    return Agent(name=name, instructions=SYSTEM_PROMPT, model=model, tools=[_get_weather])


def _llm_calls(result, model: str | None) -> list[dict]:
    """One normalised usage dict per model HTTP call (result.raw_responses), for ``llm_calls``.

    OpenAI reports cached prompt tokens as a *subset* of ``input_tokens``; the common table uses
    billing semantics (input excludes cache reads), so the cached part is subtracted here.
    """
    calls: list[dict] = []
    for resp in result.raw_responses:
        u = resp.usage
        itd = getattr(u, "input_tokens_details", None)
        cached = getattr(itd, "cached_tokens", None) if itd else None
        calls.append(
            {
                "provider": "openai",
                "model": model,  # responses don't carry the model; taken from the agent
                "provider_response_id": resp.response_id,
                "input_tokens": (u.input_tokens or 0) - (cached or 0),
                "output_tokens": u.output_tokens or 0,
                "cached_tokens": cached,
                "raw": {
                    "input_tokens": u.input_tokens,
                    "output_tokens": u.output_tokens,
                    "total_tokens": u.total_tokens,
                    "cached_tokens": cached,
                },
            }
        )
    return calls


def _record_failed_turn(
    store: OpenAIAgentsStore, tenant_id: str, conversation_id: str, model: str, exc: Exception, latency_ms: int
) -> None:
    """Best-effort error-turn record: a usage row with status='error' + conversation status.

    Failures here are swallowed so the original SDK exception is what propagates.
    """
    try:
        with store.turn(tenant_id, conversation_id):
            turn_index = store.next_turn_index(tenant_id, conversation_id)
            store.append_usage(
                tenant_id,
                conversation_id,
                turn_index,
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
    itd = getattr(usage, "input_tokens_details", None)
    otd = getattr(usage, "output_tokens_details", None)
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": getattr(itd, "cached_tokens", None) if itd else None,
        "reasoning_tokens": getattr(otd, "reasoning_tokens", None) if otd else None,
        "requests": usage.requests,
    }


def _walk_images(items: list[dict]):
    """Yield every input_image part dict, so blob (de)hydration can rewrite its image_url in place."""
    for item in items:
        content = item.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "input_image":
                    yield part


def _hydrate(items: list[dict], blobs: BlobStore, tenant_id: str) -> list[dict]:
    for part in _walk_images(items):
        url = part.get("image_url")
        if isinstance(url, str) and is_blob_ref(url):
            data, media_type = blobs.get(url, tenant_id=tenant_id)
            part["image_url"] = to_data_uri(data, media_type)
    return items


def _dehydrate(items: list[dict], blobs: BlobStore, tenant_id: str) -> list[dict]:
    for part in _walk_images(items):
        url = part.get("image_url")
        if isinstance(url, str) and url.startswith("data:"):
            media_type, data = parse_data_uri(url)
            part["image_url"] = blobs.put(data, media_type, tenant_id=tenant_id)
    return items


def _user_item(prompt: str, image: tuple[bytes, str] | None) -> dict:
    if image is None:
        return {"role": "user", "content": prompt}
    data, media_type = image
    return {
        "role": "user",
        "content": [
            {"type": "input_text", "text": prompt},
            {"type": "input_image", "detail": "auto", "image_url": to_data_uri(data, media_type)},
        ],
    }


def ask(
    store: OpenAIAgentsStore,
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
    model = model or openai_agents_model()
    store.ensure_conversation(tenant_id, conversation_id, user_id=user_id, agent_id=agent_id, metadata=metadata)

    history = store.load_items(tenant_id, conversation_id)
    if blobs is not None:
        history = _hydrate(history, blobs, tenant_id)

    user_item = _user_item(prompt, image)
    started = time.perf_counter()
    try:
        # The store holds the SDK's input-item dictionaries without importing the SDK.
        inputs = cast(list[TResponseInputItem], history + [user_item])
        result = Runner.run_sync(_build_agent(model, agent_id or "Assistant"), inputs)
    except Exception as exc:
        # A failed turn still leaves a record (error rate / failed-attempt latency are metrics too);
        # the transcript stays clean — no messages are written, so a retry replays unchanged history.
        _record_failed_turn(store, tenant_id, conversation_id, model, exc, int((time.perf_counter() - started) * 1000))
        raise
    latency_ms = int((time.perf_counter() - started) * 1000)

    new_items = result.new_items
    produced = [dict(ri.to_input_item()) for ri in new_items]
    to_persist = [user_item, *produced]
    if blobs is not None:
        to_persist = _dehydrate(to_persist, blobs, tenant_id)
    # Per-item agent: the user turn has no producing agent; each produced item carries RunItem.agent
    # (this is what differs across a handoff).
    agent_ids = [None, *[getattr(item.agent, "name", None) for item in new_items]]

    usage = _usage_dict(result.context_wrapper.usage)
    usage["tool_calls"] = sum(1 for item in produced if item.get("type") == "function_call")
    usage["latency_ms"] = latency_ms

    # One transaction per turn: messages + per-turn usage + per-call usage commit together, and the
    # conversation row lock serialises concurrent turns (seq/turn_index allocation is race-free).
    with store.turn(tenant_id, conversation_id):
        turn_index = store.next_turn_index(tenant_id, conversation_id)
        store.append_items(tenant_id, conversation_id, turn_index, to_persist, agent_ids, sdk_version=SDK_VERSION)
        store.append_usage(tenant_id, conversation_id, turn_index, model, usage)
        store.append_llm_calls(tenant_id, conversation_id, turn_index, _llm_calls(result, model))

    return TurnResult(
        sdk="openai_agents",
        conversation_id=conversation_id,
        turn_index=turn_index,
        output=str(result.final_output),
        input_tokens=usage["input_tokens"],
        output_tokens=usage["output_tokens"],
    )
