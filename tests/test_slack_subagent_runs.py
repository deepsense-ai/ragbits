"""A Slack reply shows each declared sub-agent's run on a task card (ADR 0247).

A top-level run (``ragbits.subagent``, ADR 0244) is a card from its ``RUN_STARTED`` to its
``RUN_FINISHED`` / ``RUN_ERROR``, taking over the card of the tool call that delegated to it. What a
finished run found, or why it failed, is one line on that card in the asker's own DM, and nothing in
a shared space; a run's input, its text, its own calls and the runs it calls never reach Slack.

The renderer fakes are ``test_slack_renderer``'s.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from ag_ui.core import CustomEvent, ToolCallEndEvent, ToolCallResultEvent, ToolCallStartEvent
from rb2.slack.renderer import PLAN_WORKING, Audience, plan_done, run_summary
from test_slack_renderer import SECRET, ChunkSlack, FakeSlack, render, text

# --- the envelopes a sub-run streams --------------------------------------------------------------


def envelope(run_id: str, event: dict, **start: Any) -> CustomEvent:
    return CustomEvent(name="ragbits.subagent", value={"runId": run_id, "name": "researcher", "event": event, **start})


def started(run_id: str, *, call: str | None = None, label: str | None = "Researcher") -> CustomEvent:
    return envelope(
        run_id,
        {"type": "RUN_STARTED", "threadId": "conv-1", "runId": run_id, "parentRunId": "r"},
        label=label,
        framework="pydantic_ai",
        parentToolCallId=call,
        input={"task": f"look up {SECRET}"},
    )


def working(run_id: str) -> list[CustomEvent]:
    """What a run streams between its start and its end: text, a call of its own, and a nested run."""
    nested = {
        "type": "CUSTOM",
        "name": "ragbits.subagent",
        "value": {
            "runId": f"{run_id}-child",
            "name": "fact_checker",
            "label": "Fact checker",
            "event": {"type": "RUN_STARTED", "threadId": "conv-1", "runId": f"{run_id}-child"},
        },
    }
    return [
        envelope(run_id, {"type": "TEXT_MESSAGE_START", "messageId": f"{run_id}-m", "role": "assistant"}),
        envelope(run_id, {"type": "TEXT_MESSAGE_CONTENT", "messageId": f"{run_id}-m", "delta": f"inner {SECRET}"}),
        envelope(run_id, {"type": "TEXT_MESSAGE_END", "messageId": f"{run_id}-m"}),
        envelope(run_id, {"type": "TOOL_CALL_START", "toolCallId": f"{run_id}-s", "toolCallName": "web_search"}),
        envelope(run_id, {"type": "TOOL_CALL_END", "toolCallId": f"{run_id}-s"}),
        envelope(run_id, nested),
    ]


def finished(run_id: str, result: Any = None) -> CustomEvent:
    if result is None:
        result = {"headline": "Late spring is best", "sources": [SECRET]}
    return envelope(run_id, {"type": "RUN_FINISHED", "threadId": "conv-1", "runId": run_id, "result": result})


def failed(run_id: str, message: str = "Upstream: provider returned 503\nTraceback …") -> CustomEvent:
    return envelope(run_id, {"type": "RUN_ERROR", "message": message})


def call_starts(call: str, name: str = "researcher") -> list:
    return [ToolCallStartEvent(tool_call_id=call, tool_call_name=name), ToolCallEndEvent(tool_call_id=call)]


def call_returns(call: str) -> ToolCallResultEvent:
    return ToolCallResultEvent(message_id=f"{call}-r", tool_call_id=call, content=f"result with {SECRET}")


def delegated(call: str, run_id: str, end: CustomEvent | None = None) -> list:
    """A tool call that delegates to a run, start to return."""
    return [
        *call_starts(call),
        started(run_id, call=call),
        *working(run_id),
        end if end is not None else finished(run_id),
        call_returns(call),
    ]


def task_ids(slack: ChunkSlack) -> set[str]:
    return {c["id"] for c in slack.all_chunks() if c["type"] == "task_update"}


# --- the card -------------------------------------------------------------------------------------


async def test_a_run_takes_over_the_card_of_the_call_that_delegated_to_it():
    slack = ChunkSlack()
    await render(slack, [*delegated("t1", "run-1"), *text("Go in May.")], audience=Audience.PERSONAL)

    assert task_ids(slack) == {"t1"}  # one delegation, shown one way
    updates = slack.tasks("t1")
    assert [(u["title"], u["status"]) for u in updates] == [
        ("researcher", "in_progress"),
        ("Researcher", "in_progress"),
        ("Researcher", "complete"),
    ]
    assert updates[-1]["output"] == "Late spring is best"
    # the call returning after its run said everything sends nothing more
    assert slack.chunk_text() == "Go in May."


async def test_only_its_start_and_its_end_change_what_slack_shows():
    """Its text, its own calls and the runs it calls are its card's to stand for: nothing streams."""
    slack = ChunkSlack()
    await render(slack, [started("run-1"), *working("run-1"), finished("run-1"), *text("Done.")])

    assert task_ids(slack) == {"subagent:run-1"}
    assert [u["status"] for u in slack.tasks("subagent:run-1")] == ["in_progress", "complete"]
    assert "Fact checker" not in slack.everything() and "web_search" not in slack.everything()
    assert slack.chunk_text() == "Done."


async def test_the_title_is_the_label_else_the_name():
    slack = ChunkSlack()
    await render(slack, [started("run-1", label=None), finished("run-1"), *text("Done.")])

    assert {u["title"] for u in slack.tasks("subagent:run-1")} == {"researcher"}


async def test_a_run_naming_no_call_or_a_call_without_a_card_opens_a_card_of_its_own():
    slack = ChunkSlack()
    await render(
        slack,
        [
            started("run-1"),
            finished("run-1"),
            started("run-2", call="never-shown"),
            finished("run-2"),
            *text("Done."),
        ],
    )

    assert task_ids(slack) == {"subagent:run-1", "subagent:run-2"}


async def test_a_failed_run_is_an_error_card():
    slack = ChunkSlack()
    await render(slack, [*delegated("t1", "run-1", end=failed("run-1")), *text("Sorry.")])

    assert slack.tasks("t1")[-1]["status"] == "error"


async def test_a_run_the_turn_ends_before_it_finished_closes_as_an_error_not_done():
    slack = ChunkSlack()
    await render(slack, [*call_starts("t1"), started("run-1", call="t1"), *working("run-1"), *text("Out of time.")])

    assert slack.tasks("t1")[-1]["status"] == "error"


async def test_a_second_start_of_one_run_changes_nothing():
    slack = ChunkSlack()
    await render(slack, [started("run-1"), started("run-1", label="Renamed"), finished("run-1"), *text("Done.")])

    assert {u["title"] for u in slack.tasks("subagent:run-1")} == {"Researcher"}


@pytest.mark.parametrize(
    "value",
    [
        {"name": "researcher", "event": {"type": "RUN_STARTED"}},  # no run id
        {"runId": "", "event": {"type": "RUN_STARTED"}},
        {"runId": "run-1", "event": "RUN_STARTED"},  # not an event
        {"runId": "run-1"},
        {"runId": "run-1", "event": {"type": "RUN_FINISHED"}},  # an end with no start
        "not even a mapping",
    ],
)
async def test_a_malformed_envelope_is_ignored(value):
    slack = ChunkSlack()
    await render(slack, [CustomEvent(name="ragbits.subagent", value=value), *text("Done.")])

    assert task_ids(slack) == set()
    assert slack.chunk_text() == "Done."


# --- what a card says, and to whom ---------------------------------------------------------------


async def test_a_finished_cards_line_is_the_askers_alone():
    events = [*delegated("t1", "run-1"), *delegated("t2", "run-2", end=failed("run-2")), *text("Done.")]
    personal, shared = ChunkSlack(), ChunkSlack()
    await render(personal, events, audience=Audience.PERSONAL)
    await render(shared, events)

    assert personal.tasks("t1")[-1]["output"] == "Late spring is best"
    assert personal.tasks("t2")[-1]["output"] == "Upstream: provider returned 503"
    for task_id in ("t1", "t2"):
        assert "output" not in shared.tasks(task_id)[-1] and "details" not in shared.tasks(task_id)[-1]
    assert "Late spring" not in shared.everything() and "503" not in shared.everything()


async def test_a_runs_input_text_calls_and_tool_results_never_reach_slack_in_any_audience():
    events = [*delegated("t1", "run-1"), *text("Done.")]
    for audience in (Audience.PERSONAL, Audience.SHARED):
        slack = ChunkSlack()
        await render(slack, events, audience=audience)
        assert SECRET not in slack.everything()


async def test_a_finished_cards_line_defuses_broadcast_mentions():
    slack = ChunkSlack()
    await render(
        slack,
        [started("run-1"), finished("run-1", {"summary": "Tell <!channel> it is done"}), *text("Done.")],
        audience=Audience.PERSONAL,
    )

    assert slack.tasks("subagent:run-1")[-1]["output"] == "Tell @channel it is done"
    assert "<!channel>" not in slack.everything()


@pytest.mark.parametrize(
    "result, line",
    [
        ("Late spring.", "Late spring."),
        (42, "42"),
        (2.5, "2.5"),
        (True, None),
        (None, None),
        ({"summary": "s", "headline": "h"}, "s"),
        ({"title": "t", "answer": "a"}, "t"),
        ({"result": "r", "description": "d"}, "d"),
        ({"headline": 3, "text": "the text"}, "the text"),
        ({"items": ["a", "b"]}, None),
        ({"nested": {"summary": "too deep"}}, None),
        (["a", "b"], None),
        ('{"headline": "serialised"}', None),
        ("[1, 2]", None),
        ("\n\n  first   line \nsecond", "first line"),
        ("   ", None),
        ("x" * 300, "x" * 199 + "…"),
    ],
)
def test_run_summary_is_one_line_of_text_from_a_known_field_or_nothing(result, line):
    assert run_summary(result) == line


# --- the ×N card a tool's calls share (ADR 0228) -------------------------------------------------


async def test_a_later_call_counted_on_a_shared_card_leaves_it_for_a_card_of_its_own():
    slack = ChunkSlack()
    await render(
        slack,
        [
            *call_starts("t1"),
            *call_starts("t2"),
            started("run-2", call="t2"),
            finished("run-2"),
            call_returns("t2"),
            call_returns("t1"),
            *text("Done."),
        ],
    )

    assert slack.tasks("t1")[0]["title"] == "researcher" and slack.tasks("t1")[1]["title"] == "researcher ×2"
    assert slack.tasks("t1")[-1]["title"] == "researcher"  # counts its first call alone again
    assert slack.tasks("t1")[-1]["status"] == "complete"
    assert [(u["title"], u["status"]) for u in slack.tasks("t2")] == [
        ("Researcher", "in_progress"),
        ("Researcher", "complete"),
    ]


async def test_the_shared_cards_first_call_keeps_the_card_and_the_rest_move_to_a_new_one():
    slack = ChunkSlack()
    await render(
        slack,
        [
            *call_starts("t1"),
            *call_starts("t2"),
            *call_starts("t3"),
            started("run-1", call="t1"),
            call_returns("t2"),
            call_returns("t3"),
            finished("run-1"),
            call_returns("t1"),
            *text("Done."),
        ],
    )

    assert slack.tasks("t1")[-1]["title"] == "Researcher"
    assert slack.tasks("t1")[-1]["status"] == "complete"
    rest = slack.tasks("t2")
    assert rest[0]["title"] == "researcher ×2"
    assert rest[-1]["status"] == "complete"
    assert slack.tasks("t3") == []  # counted on t2's card, not a card of its own


async def test_a_later_call_of_the_tool_opens_a_card_rather_than_joining_a_runs():
    slack = ChunkSlack()
    await render(
        slack,
        [*delegated("t1", "run-1"), *call_starts("t2"), call_returns("t2"), *text("Done.")],
    )

    assert task_ids(slack) == {"t1", "t2"}
    assert slack.tasks("t1")[-1]["title"] == "Researcher"
    assert slack.tasks("t2")[-1]["title"] == "researcher"


# --- without chunks, and in a plan -------------------------------------------------------------------


async def test_without_chunks_a_runs_start_is_the_status_line():
    slack = FakeSlack()
    await render(slack, [started("run-1"), *working("run-1"), finished("run-1"), *text("Done.")])

    assert "is working on Researcher…" in [c["status"] for c in slack.named("set_status")]
    assert SECRET not in slack.everything()


async def test_a_plan_counts_a_run_as_one_step():
    slack = ChunkSlack()
    await render(
        slack,
        [*delegated("t1", "run-1"), started("run-2"), finished("run-2"), *text("Done.")],
        task_display_mode="plan",
    )

    titles = [c["title"] for c in slack.all_chunks() if c["type"] == "plan_update"]
    assert titles[0] == PLAN_WORKING and titles[-1] == plan_done(2)


def test_the_fixtures_carry_what_must_never_leak():
    """Guards the leak tests above: the secret is really in the input, the text and the result."""
    events = delegated("t1", "run-1")
    dumped = json.dumps([e.model_dump() for e in events], default=str)
    assert dumped.count(SECRET) >= 4
