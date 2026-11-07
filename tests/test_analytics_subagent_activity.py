"""Analytics counts a declared sub-agent's run as sub-agent activity (ADR 0246, projection per ADR 0251).

Two halves: the Python projection (``rb2.db.analytics.calculation_row``) that cuts a
``ragbits.subagent`` envelope down to the start it carries before anything crosses into the Rust
calculation, and the subagent facts the calculation then derives (``rb2.analytics.turns.turn_facts``).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from rb2.analytics.turns import turn_facts
from rb2.db.analytics import calculation_row

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
SECRET = "sk-live-do-not-count"


def envelope(run_id: str, event: dict, *, name: str = "researcher", **start) -> dict:
    return {"name": "ragbits.subagent", "value": {"runId": run_id, "name": name, "event": event, **start}}


def run_started(run_id: str, *, name: str = "researcher", label: str | None = "Researcher") -> dict:
    return envelope(
        run_id,
        {"type": "RUN_STARTED", "threadId": "c", "runId": run_id, "parentRunId": "turn"},
        name=name,
        label=label,
        framework="pydantic_ai",
        parentToolCallId="call-1",
        input={"task": f"look up {SECRET}"},
    )


def nested(outer_run: str, inner: dict) -> dict:
    """``inner`` (a whole envelope event) as it rides inside ``outer_run``'s stream."""
    return envelope(outer_run, {"type": "CUSTOM", **inner})


def row(event: dict, sequence: int = 0, *, turn_index: int = 0) -> tuple:
    return (
        ("t", "c", sequence),
        {"turn_index": turn_index, "event_type": "CUSTOM", "event": event, "created_at": NOW},
    )


def _turn() -> dict:
    return {
        "sdk": "agent",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "input_tokens": 1,
        "output_tokens": 1,
        "tool_calls": 0,
        "status": "ok",
        "created_at": NOW,
    }


def subagents_of(events: list[tuple]) -> list[tuple[int, str]]:
    _, facts, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="agent",
        turn_rows=[(("t", "c", 0, 0), _turn()), (("t", "c", 1, 0), _turn())],
        call_rows=[],
        event_rows=events,
    )
    return [(fact.turn_index, fact.subagent) for fact in facts]


# --- the projection -------------------------------------------------------------------------------


def _projected(event: dict) -> dict:
    return calculation_row({**row(event)[1]}, table="agui_events")["event"]


def test_a_start_envelope_is_cut_to_its_run_label_name_and_event_type() -> None:
    assert _projected(run_started("run-1")) == {
        "name": "ragbits.subagent",
        "value": {"runId": "run-1", "label": "Researcher", "name": "researcher", "event": {"type": "RUN_STARTED"}},
    }


@pytest.mark.parametrize(
    "inner",
    [
        {"type": "RUN_FINISHED", "threadId": "c", "runId": "run-1", "result": {"headline": SECRET}},
        {"type": "RUN_ERROR", "message": SECRET},
    ],
)
def test_a_runs_end_crosses_as_its_run_and_event_type_alone(inner: dict) -> None:
    # ADR 0251: the end crosses to time the run and say how it ended — never its result or message.
    projected = _projected(envelope("run-1", inner))

    assert projected == {"name": "ragbits.subagent", "value": {"runId": "run-1", "event": {"type": inner["type"]}}}
    assert SECRET not in json.dumps(projected)


@pytest.mark.parametrize(
    "inner",
    [
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": SECRET},
        {"type": "TOOL_CALL_ARGS", "toolCallId": "x", "delta": json.dumps({"q": SECRET})},
        {"type": "CUSTOM", "name": "probe.other", "value": {"label": SECRET}},
    ],
)
def test_every_other_envelope_keeps_only_its_name(inner: dict) -> None:
    assert _projected(envelope("run-1", inner)) == {"name": "ragbits.subagent"}


def test_a_nested_start_is_cut_and_rewrapped_as_deep_as_it_was() -> None:
    deep = nested("outer", nested("middle", run_started("inner", name="fact_checker", label=None)))

    projected = _projected(deep)

    start = {"runId": "inner", "label": None, "name": "fact_checker", "event": {"type": "RUN_STARTED"}}
    wrapped = {"event": {"type": "CUSTOM", "name": "ragbits.subagent", "value": start}}
    assert projected == {
        "name": "ragbits.subagent",
        "value": {"event": {"type": "CUSTOM", "name": "ragbits.subagent", "value": wrapped}},
    }
    assert SECRET not in json.dumps(projected)


def test_nothing_of_a_runs_input_text_or_output_crosses_the_seam() -> None:
    events = [
        run_started("run-1"),
        envelope("run-1", {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": SECRET}),
        nested("run-1", run_started("run-2", name="fact_checker")),
        envelope("run-1", {"type": "RUN_FINISHED", "threadId": "c", "runId": "run-1", "result": SECRET}),
    ]

    assert SECRET not in json.dumps([_projected(event) for event in events])


@pytest.mark.parametrize(
    "value",
    [None, "text", [], {}, {"event": "RUN_STARTED"}, {"event": {"type": "CUSTOM", "name": "ragbits.subagent"}}],
)
def test_a_malformed_envelope_projects_to_its_name_alone(value) -> None:
    assert _projected({"name": "ragbits.subagent", "value": value}) == {"name": "ragbits.subagent"}


# --- the facts the calculation derives -------------------------------------------------------------


def test_a_run_counts_once_under_its_label_however_many_events_it_streams_and_however_it_ended() -> None:
    events = [
        row(run_started("run-1"), 0),
        row(envelope("run-1", {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "hi"}), 1),
        row(envelope("run-1", {"type": "RUN_ERROR", "message": "down"}), 2),
        row(run_started("run-2", name="writer", label=None), 3, turn_index=1),  # never finished
    ]

    assert subagents_of(events) == [(0, "Researcher"), (1, "writer")]


def test_an_empty_label_falls_back_to_the_declared_name() -> None:
    assert subagents_of([row(run_started("run-1", label=""))]) == [(0, "researcher")]


def test_two_runs_of_one_sub_agent_in_a_turn_are_one_row() -> None:
    assert subagents_of([row(run_started("run-1"), 0), row(run_started("run-2"), 1)]) == [(0, "Researcher")]


def test_a_nested_run_counts_too_at_any_depth() -> None:
    events = [
        row(run_started("outer"), 0),
        row(nested("outer", run_started("child", name="fact_checker", label="Fact checker")), 1),
        row(nested("outer", nested("child", run_started("grandchild", name="quoter", label=None))), 2),
    ]

    assert sorted(subagents_of(events)) == [(0, "Fact checker"), (0, "Researcher"), (0, "quoter")]


def test_a_run_and_a_card_row_under_one_label_are_one_row() -> None:
    card = {
        "turn_index": 0,
        "event_type": "ACTIVITY_SNAPSHOT",
        "event": {"activityType": "SUBAGENTS", "content": {"subagents": [{"label": "Researcher"}]}},
        "created_at": NOW,
    }

    assert subagents_of([row(run_started("run-1")), (("t", "c", 1), card)]) == [(0, "Researcher")]


def test_envelopes_that_start_no_run_count_nothing() -> None:
    events = [
        row(envelope("run-1", {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "hi"})),
        row(envelope("run-1", {"type": "RUN_FINISHED", "threadId": "c", "runId": "run-1"}), 1),
        row({"name": "ragbits.subagent", "value": {"event": {"type": "RUN_STARTED"}}}, 2),  # no name, no label
        row({"name": "ragbits.subagent", "value": "malformed"}, 3),
    ]

    assert subagents_of(events) == []
