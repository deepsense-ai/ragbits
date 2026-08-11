"""Pure tests for the adapters' journal writes — no DB, no network.

The Pydantic side drives the real adapter with ``FunctionModel``; the ``journal_delta`` tests
cover the pure prefix logic both adapters (and the serve layer's function-shape cut) share. The
integrity oracle everywhere: concatenating the journal chunks must reproduce ``ctx.new_memory``
(the full state).
"""

from __future__ import annotations

import json

import pytest
from ag_ui.core import EventType
from pydantic_ai import Agent, ModelMessagesTypeAdapter
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import FunctionModel
from rb2.core.adapter import AdapterCut, ContextWindowExceededError, Rewritten
from rb2.serve.agents.base import ContextWindowExceededError
from rb2.history.memory_journal import journal_delta

from tests.test_compaction import CONTEXT_BODY, _ctx, _history, _run_input, _summarizer


def _entries_as_messages(entries: list[bytes]) -> list:
    combined: list = []
    for chunk in entries:
        combined.extend(json.loads(chunk))
    return combined


def _journal_agent(reply: str = "noted") -> Agent:
    async def stream_fn(messages, info):
        yield reply

    return Agent(FunctionModel(stream_function=stream_fn))


# --- Pydantic AI: the turn's delta ------------------------------------------------------------------


async def test_journal_turn_emits_only_the_new_messages():
    adapter = PydanticAgentAdapter(agent=_journal_agent())
    history = _history(5)
    ctx = _ctx(history)

    events = [event async for event in adapter.stream(ctx)]

    assert any(e.type == EventType.RUN_FINISHED for e in events)
    assert ctx.new_memory_checkpoint is None
    assert ctx.new_memory_entries is not None and len(ctx.new_memory_entries) == 1
    delta = _entries_as_messages(ctx.new_memory_entries)
    full = json.loads(ctx.new_memory)
    # integrity oracle: stored history + this turn's delta == the full state
    assert json.loads(bytes(ModelMessagesTypeAdapter.dump_json(history))) + delta == full
    assert len(delta) < len(full)  # it is a delta, not a rewrite
    # journal rows are stamped with the producing wire format: family + dist version
    assert ctx.memory_sdk == "pydantic_ai"
    assert ctx.memory_sdk_version


# --- Pydantic AI: compaction rewrites history -> checkpoint ------------------------------------------


async def test_compaction_retry_lands_as_a_checkpoint():
    calls = {"runs": 0}

    async def flaky_stream(messages, info):
        calls["runs"] += 1
        if calls["runs"] == 1:
            raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)
        yield "recovered"

    adapter = PydanticAgentAdapter(
        agent=Agent(FunctionModel(stream_function=flaky_stream)),
        compaction_model=_summarizer([]),
    )
    ctx = _ctx(_history(20))
    events = [event async for event in adapter.stream(ctx)]

    assert calls["runs"] == 2 and EventType.RUN_ERROR not in [e.type for e in events]
    assert ctx.new_memory_entries is None  # the old journal rows no longer prefix this history
    assert ctx.new_memory_checkpoint is not None
    assert ctx.new_memory_checkpoint == bytes(ctx.new_memory)  # checkpoint IS the full history


async def test_mid_reply_give_up_also_checkpoints():
    async def mid_reply_fail(messages, info):
        yield "partial, then "
        raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)

    adapter = PydanticAgentAdapter(
        agent=Agent(FunctionModel(stream_function=mid_reply_fail)),
        compaction_model=_summarizer([]),
    )
    ctx = _ctx(_history(20))
    with pytest.raises(ContextWindowExceededError):
        async for _ in adapter.stream(ctx):
            pass
    assert ctx.new_memory_checkpoint == bytes(ctx.new_memory)  # compacted history, checkpoint-shaped


# --- OpenAI: the pure prefix logic -------------------------------------------------------------------


def test_journal_delta_intact_prefix_yields_only_new_items():
    prior = [{"role": "user", "content": "q0"}, {"id": "m0", "type": "message", "role": "assistant"}]
    full = [*prior, {"role": "user", "content": "q1"}, {"id": "m1", "type": "message", "role": "assistant"}]
    kind, payload = journal_delta(prior, full)
    assert kind == "entry"
    assert json.loads(payload) == full[2:]


def test_journal_delta_rewritten_prefix_yields_a_checkpoint():
    prior = [{"role": "user", "content": "q0"}, {"id": "m0", "type": "message", "role": "assistant"}]
    compacted = [{"type": "compaction", "id": "cmp_1"}, {"role": "user", "content": "q1"}]
    kind, payload = journal_delta(prior, compacted)
    assert kind == "checkpoint"
    assert json.loads(payload) == compacted


def test_journal_delta_empty_prior_is_a_first_turn_entry():
    full = [{"role": "user", "content": "q0"}, {"id": "m0", "type": "message", "role": "assistant"}]
    kind, payload = journal_delta([], full)
    assert kind == "entry"
    assert json.loads(payload) == full


def test_run_input_helper_reuse_sanity():
    """The fixtures borrowed from test_compaction must keep their shape (guards the import)."""
    assert _run_input("hej").messages[-1].content == "hej"
