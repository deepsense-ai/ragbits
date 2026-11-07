"""Shared by the sub-agent driver tests: a served turn's outbox and billing sink, and its envelopes."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import CustomEvent
from rb2.core.subagents import SUBAGENT_EVENT
from rb2.core.turn_events import TurnEvents, reset_turn_events, set_turn_events
from rb2.core.usage import bind_llm_call_sink, reset_llm_call_sink


@dataclass
class Turn:
    outbox: TurnEvents
    billed: list[dict[str, Any]] = field(default_factory=list)

    def envelopes(self) -> list[dict[str, Any]]:
        """Everything the turn's outbox holds, each a ``ragbits.subagent`` envelope's value."""
        items = self.outbox.take()
        assert all(isinstance(item, CustomEvent) and item.name == SUBAGENT_EVENT for item in items), items
        return [item.value for item in items]


@contextlib.contextmanager
def served_turn() -> Iterator[Turn]:
    """Bind a turn's outbox and model-call sink, as the runtime does around an adapter."""
    turn = Turn(TurnEvents(thread_id="thread-1", run_id="turn-run"))
    events_token = set_turn_events(turn.outbox)
    sink_token = bind_llm_call_sink(turn.billed.extend)
    try:
        yield turn
    finally:
        reset_llm_call_sink(sink_token)
        reset_turn_events(events_token)


def types(envelopes: list[dict[str, Any]]) -> list[str]:
    return [envelope["event"]["type"] for envelope in envelopes]


def assert_one_whole_run(envelopes: list[dict[str, Any]], *, name: str, terminal: str = "RUN_FINISHED") -> None:
    """One run, of one sub-agent: core's ``RUN_STARTED`` first, its terminal last, neither in between."""
    kinds = types(envelopes)
    assert kinds[0] == "RUN_STARTED" and kinds[-1] == terminal, kinds
    assert kinds.count("RUN_STARTED") == 1 and kinds.count("RUN_FINISHED") + kinds.count("RUN_ERROR") == 1, kinds
    assert {envelope["runId"] for envelope in envelopes} == {envelopes[0]["runId"]}
    assert {envelope["name"] for envelope in envelopes} == {name}
    assert envelopes[0]["event"]["parentRunId"] == "turn-run"
