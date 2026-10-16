"""Bill a model call to the turn that caused it, whichever phase of the turn is running (ADR 0163).

A product's own model calls — a title generator, a sub-agent, PII redaction in the persistence
policy, memory extraction in an ``after_commit`` hook — are spend the agent's run never reports.
:func:`record_llm_calls` hands such calls, as ``llm_calls`` row dicts (the keys
:meth:`~rb2.history.stores.base.HistoryStore.append_llm_calls` reads, plus ``purpose``, ``at``
and ``duration_ms``), to whatever the runtime bound for the phase that is running: the turn's
buffer while the turn streams, the prepared record during preparation, a direct append to the
committed turn after commit. Outside a served turn it does nothing.

The binding is a ``ContextVar``, so a task spawned during a phase keeps billing that phase's sink.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)

LlmCallSink = Callable[[list[dict]], None]

_sink: contextvars.ContextVar[LlmCallSink | None] = contextvars.ContextVar("ragbits_llm_call_sink", default=None)


def bind_llm_call_sink(sink: LlmCallSink) -> contextvars.Token[LlmCallSink | None]:
    """Route :func:`record_llm_calls` to ``sink`` until the token is reset (runtime use only)."""
    return _sink.set(sink)


def reset_llm_call_sink(token: contextvars.Token[LlmCallSink | None]) -> None:
    """Undo :func:`bind_llm_call_sink`."""
    _sink.reset(token)


def record_llm_calls(rows: Sequence[Mapping[str, Any]]) -> None:
    """Bill ``rows`` (``llm_calls`` row dicts) to the running turn; a no-op outside one, never raises.

    A row's ``purpose`` names why the call was made; ``None`` is the agent's own run. Products must
    not use ``"answer"``: analytics shows ``None`` under that name, so the two would merge.

    After commit, a call on the runtime's event loop hands the write to a task and returns at once;
    a call from any other thread or loop (a worker thread, a hook's ``agent.run_sync`` in
    ``asyncio.to_thread``) writes right there, so never call this from inside a ``Database.awrite``
    callback, where a second write transaction deadlocks.
    """
    sink = _sink.get()
    if sink is None or not rows:
        return
    try:
        sink([dict(row) for row in rows])
    except Exception:
        logger.exception("could not record %d model call(s) for the running turn", len(rows))
