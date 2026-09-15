"""Ragbits v1 ``Usage`` → the serving layer's usage channels.

v1 already reports per-request rows (``Usage.requests`` — one ``UsageItem`` per model HTTP call,
carrying its own model id and ``estimated_cost``), which is exactly the shape ``llm_calls`` wants.
So unlike the other adapters there is nothing to normalise: no provider counts cache reads
differently here because v1 does not report cache tokens at all.

The one thing worth keeping is v1's own cost figure. ``usage_by_model_from_calls`` can only
attribute a turn-level cost when a single model served the turn; v1 knows the cost *per request*,
so :func:`usage_by_model` folds the exact per-model split back in afterwards. The same figure goes
on the ``llm_calls`` row as ``reported_cost_usd``: what v1 charged for the call, which prices it
when the registry has no row for its model (ADR 0124).

**Known gap, upstream (#275).** A turn that raises a tool confirmation under-reports by one
model call: v1's ``_stream_internal`` breaks out of its loop on the text-only summary turn *before*
``context.usage += streaming_result.usage``, so that call's tokens never reach ``AgentResultStreaming``
and there is nothing here to recover. The rows below are what v1 hands us, not an estimate — filling
the hole with a guess would be worse than the hole.
"""

from __future__ import annotations

from typing import Any

from ragbits.core.llms.base import Usage
from rb2.core.events import usage_by_model_from_calls


def llm_calls(usage: Usage | None) -> list[dict]:
    """One normalised row per model HTTP call, for the ``llm_calls`` table."""
    if usage is None:
        return []
    return [
        {
            "provider": provider_of(item.model),
            "model": model_of(item.model),
            "input_tokens": item.prompt_tokens,
            "output_tokens": item.completion_tokens,
            "reported_cost_usd": item.estimated_cost,
            "raw": {
                "prompt_tokens": item.prompt_tokens,
                "completion_tokens": item.completion_tokens,
                "total_tokens": item.total_tokens,
                "estimated_cost": item.estimated_cost,
                # The id exactly as v1 reported it, so the backend tag is not lost by normalising.
                "model_id": item.model,
            },
        }
        for item in usage.requests
    ]


def turn_usage(calls: list[dict], tool_calls: int) -> dict:
    """The turn-level aggregate stored on ``ctx.usage``, summed from its ``llm_calls`` rows.

    Derived from the rows rather than from a ``Usage`` object so that a turn spanning several runs
    (a function that fans out sequentially yields one handle per run) reports the whole turn, not
    only its last run.
    """
    inputs = sum(call["input_tokens"] for call in calls)
    outputs = sum(call["output_tokens"] for call in calls)
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "requests": len(calls),
        "estimated_cost": sum((call.get("raw") or {}).get("estimated_cost", 0.0) for call in calls),
        "tool_calls": tool_calls,
    }


def usage_by_model(calls: list[dict]) -> dict[str, dict[str, Any]]:
    """The per-model ``MessageUsage`` map for the ``ragbits.usage`` event, with v1's exact costs.

    Token arithmetic stays in ``usage_by_model_from_calls`` so it cannot fork from the other
    adapters; only ``estimated_cost`` — which v1 reports per request and core cannot infer — is
    added here.
    """
    by_model = usage_by_model_from_calls(calls)
    for call in calls:
        cost = (call.get("raw") or {}).get("estimated_cost")
        if cost is None:
            continue
        entry = by_model.get(call.get("model") or "unknown")
        if entry is not None:
            entry["estimated_cost"] = entry.get("estimated_cost", 0.0) + cost
    return by_model


#: v1 tags every usage row with its LLM *backend*, not a bare model name: ``LLM.get_model_id()`` is
#: ``"litellm:" + model_name`` (and ``mock:`` / ``local:`` on the other two classes). Nothing
#: downstream wants that tag — the pricing registry keys on ``(provider, model)`` and every cost
#: aggregation groups on the stored id — so a stored ``litellm:openai/gpt-4o-mini`` would match no
#: price and read as a model of its own. Split it into its parts here, once, at the only place
#: v1's ids enter ragbits: the backend tag goes, the routing prefix becomes the provider, and what
#: is left is the model.
_BACKENDS = ("litellm:", "mock:", "local:")


def _untagged(model_id: str) -> str:
    for backend in _BACKENDS:
        if model_id.startswith(backend):
            return model_id[len(backend) :]
    return model_id


def _parts(model_id: str) -> tuple[str | None, str]:
    """``(provider, model)`` of a v1 usage row — the routing prefix, if any, and the rest.

    Only the known backend tags are stripped, as a prefix allowlist rather than a ``split(":")``:
    a model name legitimately containing a colon (some Ollama and Bedrock ids do) must survive.
    A LiteLLM id is provider-qualified only when the caller wrote it that way, so a bare
    ``gpt-4o-mini`` carries no provider and gets ``None`` rather than a guess (LiteLLM's own default
    routing is not something this adapter should second-guess); a prefix past the first is part of
    the model (``openrouter/openai/gpt-4o`` is ``openai/gpt-4o`` at OpenRouter).
    """
    untagged = _untagged(model_id)
    provider, separator, model = untagged.partition("/")
    return (provider, model) if separator else (None, untagged)


def model_of(model_id: str) -> str:
    """The model name proper: ``litellm:openai/gpt-4o-mini`` → ``gpt-4o-mini``."""
    return _parts(model_id)[1]


def provider_of(model_id: str) -> str | None:
    """The provider of a v1 usage row: ``litellm:openai/gpt-4o-mini`` → ``openai``."""
    return _parts(model_id)[0]
