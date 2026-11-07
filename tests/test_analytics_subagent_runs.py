"""The per-run sub-agent grain (ADR 0251): what crosses the projection seam, the run facts the shared
calculation folds from it, the scan and route that carry them, and the core stamp they are timed by."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from ag_ui.core import CustomEvent, TextMessageContentEvent, TextMessageStartEvent
from rb2.analytics import SubagentRunFact, scan, subagent_run_facts
from rb2.analytics.router import _payload
from rb2.core import subagents as core_subagents
from rb2.core.events import event_to_wire
from rb2.core.subagents import SubagentOutcome, declare_subagent
from rb2.db.analytics import calculation_row
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, TURNS

NOW = datetime(2026, 11, 7, 10, 0, tzinfo=timezone.utc)
T0 = 1_790_000_000_000
SUBAGENT = "ragbits.subagent"


def _event_row(sequence: int, event: dict, *, turn_index: int = 0) -> tuple:
    row = {"turn_index": turn_index, "event_type": event["type"], "event": event, "created_at": NOW}
    return (("t", "c", sequence), row)


def _custom(value: dict) -> dict:
    return {"type": "CUSTOM", "name": SUBAGENT, "value": value}


def _start(run_id: str, at: int | None, **extra: Any) -> dict:
    inner: dict = {"type": "RUN_STARTED", "threadId": "c", "runId": run_id, "parentRunId": "turn"}
    if at is not None:
        inner["timestamp"] = at
    value = {
        "runId": run_id,
        "name": "researcher",
        "label": "Researcher",
        "framework": "fake",
        "input": {"task": "find the secret plan"},
        "parentToolCallId": "call-1",
        "event": inner,
    }
    return _custom({**value, **extra})


def _end(run_id: str, kind: str, at: int | None) -> dict:
    inner: dict = {"type": kind}
    if kind == "RUN_FINISHED":
        inner.update(threadId="c", runId=run_id, result={"answer": "the secret plan"})
    else:
        inner["message"] = "ValueError: leaked detail"
    if at is not None:
        inner["timestamp"] = at
    return _custom({"runId": run_id, "name": "researcher", "event": inner})


def _wrap(event: dict, depth: int) -> dict:
    for level in range(depth):
        event = _custom({"runId": f"parent-{level}", "name": "orchestrator", "event": event})
    return event


def _runs(events: list[dict], *, turn_indexes: tuple[int, ...] = (0,)) -> list[SubagentRunFact]:
    turn_rows = [(("t", "c", index, 0), {"status": "ok", "created_at": NOW}) for index in turn_indexes]
    return subagent_run_facts(
        tenant_id="t",
        conversation_id="c",
        agent="orchestrator",
        turn_rows=turn_rows,
        call_rows=[],
        event_rows=[_event_row(sequence, event) for sequence, event in enumerate(events)],
    )


# --- the seam ------------------------------------------------------------------------------------


def _projected(event: dict) -> dict:
    return calculation_row(_event_row(0, event)[1], table="agui_events")["event"]


def test_a_run_start_crosses_with_its_id_name_label_and_time_only() -> None:
    assert _projected(_start("r1", T0)) == {
        "name": SUBAGENT,
        "value": {
            "runId": "r1",
            "label": "Researcher",
            "name": "researcher",
            "event": {"type": "RUN_STARTED", "timestamp": T0},
        },
    }


@pytest.mark.parametrize("kind", ["RUN_FINISHED", "RUN_ERROR"])
def test_a_run_end_crosses_without_its_result_or_message(kind: str) -> None:
    projected = _projected(_end("r1", kind, T0 + 5))
    assert projected == {"name": SUBAGENT, "value": {"runId": "r1", "event": {"type": kind, "timestamp": T0 + 5}}}
    assert "secret" not in repr(projected) and "leaked" not in repr(projected)


def test_a_nested_run_s_lifecycle_crosses_wrapped_as_deep_as_it_was() -> None:
    projected = _projected(_wrap(_end("child", "RUN_ERROR", T0), 2))
    inner = projected["value"]["event"]["value"]["event"]["value"]
    assert inner == {"runId": "child", "event": {"type": "RUN_ERROR", "timestamp": T0}}
    # The wrappers carry only the structure, not the parents' ids or names.
    assert set(projected["value"]) == {"event"}
    assert set(projected["value"]["event"]["value"]) == {"event"}


def test_a_run_s_other_events_and_odd_values_do_not_cross() -> None:
    text = _custom({"runId": "r1", "name": "researcher", "event": {"type": "TEXT_MESSAGE_CONTENT", "delta": "secret"}})
    assert _projected(text) == {"name": SUBAGENT}
    odd = _start("r1", True, label={"not": "text"})  # a bool is not a timestamp, a dict is not a label
    value = _projected(odd)["value"]
    assert value["event"] == {"type": "RUN_STARTED"}
    assert value["label"] is None


# --- the fold, through the direct call -------------------------------------------------------------


def test_finished_failed_and_cancelled_runs_with_their_durations() -> None:
    runs = _runs(
        [
            _start("r1", T0),
            _start("r2", T0 + 10),
            _start("r3", T0 + 20),
            _end("r2", "RUN_ERROR", T0 + 35),
            _end("r1", "RUN_FINISHED", T0 + 1_200),
        ]
    )
    assert [(run.run_id, run.outcome, run.failed, run.cancelled, run.duration_ms) for run in runs] == [
        ("r1", "completed", 0, 0, 1_200),
        ("r2", "failed", 1, 0, 25),
        ("r3", "cancelled", 0, 1, None),
    ]
    assert {run.subagent for run in runs} == {"Researcher"}
    assert runs[0].started_at == datetime.fromtimestamp(T0 / 1000, timezone.utc)
    assert runs[0].at == NOW


def test_a_nested_run_is_a_row_of_its_own_at_its_depth() -> None:
    runs = _runs(
        [
            _start("outer", T0),
            _wrap(_start("inner", T0 + 5, label=None, name="critic"), 1),
            _wrap(_end("inner", "RUN_FINISHED", T0 + 45), 1),
            _end("outer", "RUN_FINISHED", T0 + 60),
        ]
    )
    assert [(run.subagent, run.depth, run.outcome, run.duration_ms) for run in runs] == [
        ("Researcher", 0, "completed", 60),
        ("critic", 1, "completed", 40),
    ]


def test_a_run_recorded_before_core_stamped_it_has_an_outcome_and_no_duration() -> None:
    [run] = _runs([_start("r1", None), _end("r1", "RUN_FINISHED", None)])
    assert (run.outcome, run.duration_ms, run.started_at) == ("completed", None, None)


def test_a_run_fact_round_trips_as_a_row() -> None:
    [run] = _runs([_start("r1", T0), _end("r1", "RUN_FINISHED", T0 + 7)])
    row = run.as_row()
    assert row["started_at"] == datetime.fromtimestamp(T0 / 1000, timezone.utc).isoformat()
    assert row["at"] == NOW.isoformat()
    assert (row["outcome"], row["duration_ms"], row["depth"]) == ("completed", 7, 0)


# --- the scan and the route ------------------------------------------------------------------------


def test_the_scan_and_the_facts_route_carry_the_run_table(db, tenant) -> None:
    events = [_start("r1", T0), _end("r1", "RUN_ERROR", T0 + 9), _start("r2", T0)]
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, "c"), {"sdk": "orchestrator", "user_id": "u", "created_at": NOW})
        txn.put(TURNS, (tenant, "c", 0, 0), {"sdk": "orchestrator", "status": "ok", "created_at": NOW})
        for sequence, event in enumerate(events):
            txn.put(AGUI_EVENTS, (tenant, "c", sequence), _event_row(sequence, event)[1])

    result = scan(db, tenant)
    assert [(run.run_id, run.outcome) for run in result.subagent_runs] == [("r1", "failed"), ("r2", "cancelled")]
    # The per-turn fact is unchanged: the sub-agent worked in the turn, once.
    assert [fact.subagent for fact in result.subagents] == ["Researcher"]
    payload = _payload(result, ["orchestrator"], 100)
    assert [row["duration_ms"] for row in payload["subagent_runs"]] == [9, None]
    assert payload["stats"]["returned_rows"] == 1 + 1 + 1 + 2


# --- the stamp core puts on a run ------------------------------------------------------------------


class _Driver:
    framework = "fake"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def accepts(self, agent: Any) -> bool:
        return True

    def output_type(self, agent: Any) -> Any:
        return str

    async def stream(self, agent: Any, prompt: str, *, name: str):
        yield TextMessageStartEvent(message_id="m", role="assistant")
        yield TextMessageContentEvent(message_id="m", delta="working")
        if self.fail:
            raise ValueError("no luck")
        yield SubagentOutcome(output="done")


def _record(declaration, monkeypatch) -> list[dict]:
    """Run ``declaration`` once, collecting its envelopes as the turn's event log would hold them."""
    clock = itertools.count(T0, 250)
    monkeypatch.setattr(core_subagents, "_now_ms", lambda: next(clock))
    envelopes: list[CustomEvent] = []
    token = core_subagents._deliver.set(envelopes.append)
    try:
        with pytest.raises(ValueError) if declaration.driver.fail else contextlib.nullcontext():
            asyncio.run(declaration.run("look it up"))
    finally:
        core_subagents._deliver.reset(token)
    return [event_to_wire(envelope) for envelope in envelopes]


@pytest.mark.parametrize(("fail", "outcome"), [(False, "completed"), (True, "failed")])
def test_a_declared_run_is_stamped_so_its_duration_reads_back(monkeypatch, fail: bool, outcome: str) -> None:
    declaration = declare_subagent(
        object(), name="researcher", description="Looks things up.", label="Researcher", driver=_Driver(fail)
    )
    events = _record(declaration, monkeypatch)
    lifecycle = [event["value"]["event"] for event in events if event["value"]["event"]["type"].startswith("RUN_")]
    assert [event["timestamp"] for event in lifecycle] == [T0, T0 + 250]
    [run] = _runs(events)
    assert (run.subagent, run.outcome, run.duration_ms) == ("Researcher", outcome, 250)
    assert run.started_at == datetime.fromtimestamp(T0 / 1000, timezone.utc)
    assert run.started_at + timedelta(milliseconds=250) == datetime.fromtimestamp((T0 + 250) / 1000, timezone.utc)
