"""A tool cites documents for the answer its turn produces.

Each test drives a real :class:`AgentRuntime` turn with a stub adapter whose "tool" cites, the way
an SDK's tool loop would call one.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import rb2
from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    RunAgentInput,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    UserMessage,
)
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext
from rb2.core.events import DOCUMENT_SOURCE_EVENT
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.db import Database

OWNER = Principal("owner", "tenant")

Step = Callable[[], Awaitable[None]] | list[BaseEvent]


class Scripted:
    """An adapter that plays a script: an awaitable is a tool call, a list is events it yields."""

    sdk = "tooling"

    def __init__(self, script: list[Step], *, finish: bool = True) -> None:
        self.script = script
        self.finish = finish

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        ctx.memory_outcome = NoMemory(NoMemoryReason.WITHHELD)
        run = ctx.run_input
        yield RunStartedEvent(thread_id=run.thread_id, run_id=run.run_id)
        for step in self.script:
            if callable(step):
                await step()
            else:
                for event in step:
                    yield event
        if self.finish:
            yield RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id)


def _answer(text: str, message_id: str) -> list[BaseEvent]:
    return [
        TextMessageStartEvent(message_id=message_id, role="assistant"),
        TextMessageContentEvent(message_id=message_id, delta=text),
        TextMessageEndEvent(message_id=message_id),
    ]


def _turn(thread: str) -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread,
        run_id=f"run-{thread}",
        messages=[UserMessage(id=f"user-{thread}", content="go")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": "tooling"},
    )


def _label(event: BaseEvent) -> str:
    return f"CUSTOM:{event.name}" if isinstance(event, CustomEvent) else event.type.value


def _sources(wire: list[BaseEvent]) -> list[CustomEvent]:
    return [e for e in wire if isinstance(e, CustomEvent) and e.name == DOCUMENT_SOURCE_EVENT]


async def _run(runtime: AgentRuntime, thread: str) -> list[BaseEvent]:
    return [event async for event in await runtime.run_turn(OWNER, _turn(thread), channel="web")]


async def _stored_labels(runtime: AgentRuntime, thread: str) -> list[str]:
    conversation = await runtime.read_conversation(OWNER, thread)
    assert conversation is not None
    [turn] = conversation["turns"]
    return [f"CUSTOM:{event['name']}" if event["type"] == "CUSTOM" else event["type"] for event in turn["events"]]


@pytest.fixture
def db_factory(tmp_path: Path) -> Callable[[], Database]:
    return lambda: Database.open(tmp_path / "turns.redb")


def test_the_event_name_is_the_reserved_wire_name() -> None:
    """`emit_event` refuses this name, so the runtime must carry it."""
    assert DOCUMENT_SOURCE_EVENT == "ragbits.document_source"


async def test_citation_binds_to_the_next_assistant_message(db_factory) -> None:
    """A source cited before the answer rides on that answer's messageId, right after its START."""

    async def tool() -> None:
        assert rb2.cite_document("d1", "Polityka urlopowa", metadata={"webUrl": "https://x/d1"}) is True

    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": Scripted([tool, _answer("done", "m1")])}):
        wire = await _run(runtime, "bind")
        stored = await _stored_labels(runtime, "bind")

    [source] = _sources(wire)
    assert source.value["messageId"] == "m1"
    assert source.value["id"] == "d1"
    assert source.value["title"] == "Polityka urlopowa"
    assert source.value["metadata"] == {"webUrl": "https://x/d1"}

    labels = [_label(event) for event in wire]
    assert labels.index(f"CUSTOM:{DOCUMENT_SOURCE_EVENT}") == labels.index("TEXT_MESSAGE_START") + 1
    # Logged where it streamed, so a replay shows the answer carrying its sources.
    assert f"CUSTOM:{DOCUMENT_SOURCE_EVENT}" in stored


async def test_two_answers_get_their_own_sources(db_factory) -> None:
    """cite → answer → cite → answer files each source under the answer that followed it."""

    async def cite_first() -> None:
        rb2.cite_document("d1", "Pierwszy")

    async def cite_second() -> None:
        rb2.cite_document("d2", "Drugi")

    script: list[Step] = [cite_first, _answer("one", "m1"), cite_second, _answer("two", "m2")]
    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": Scripted(script)}):
        wire = await _run(runtime, "two")

    assert [(s.value["id"], s.value["messageId"]) for s in _sources(wire)] == [("d1", "m1"), ("d2", "m2")]


async def test_a_citation_with_no_answer_is_dropped_with_a_warning(db_factory, caplog) -> None:
    """A turn that never starts an assistant message has nothing to hang a source on."""

    async def tool() -> None:
        rb2.cite_document("d1", "Osierocony")

    runtime = AgentRuntime()
    with caplog.at_level(logging.WARNING):
        async with runtime.lifespan(db_factory, {"tooling": Scripted([tool])}):
            wire = await _run(runtime, "orphan")

    assert _sources(wire) == []
    assert "document source" in caplog.text.lower()


async def test_sources_wait_for_an_assistant_message_not_any_message(db_factory) -> None:
    """`TextMessageRole` allows user/system/developer; only the answer carries an answer's sources."""

    async def tool() -> None:
        rb2.cite_document("d1", "Polityka urlopowa")

    not_the_answer = [
        TextMessageStartEvent(message_id="u1", role="user"),
        TextMessageEndEvent(message_id="u1"),
    ]
    script: list[Step] = [tool, not_the_answer, _answer("done", "m1")]
    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": Scripted(script)}):
        wire = await _run(runtime, "roles")

    [source] = _sources(wire)
    assert source.value["messageId"] == "m1"


def test_metadata_that_cannot_reach_the_wire_is_refused_at_the_call_site() -> None:
    class NotJson:
        pass

    with pytest.raises(ValueError):
        rb2.cite_document("d1", "Polityka urlopowa", metadata={"found": NotJson()})


def test_metadata_with_a_cycle_is_refused() -> None:
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValueError):
        rb2.cite_document("d1", "Polityka urlopowa", metadata=cyclic)


async def test_metadata_is_copied_so_a_reused_dict_cannot_rewrite_an_earlier_citation(db_factory) -> None:
    """Nothing is serialized until the answer starts, so a dict held by reference would drift."""
    shared = {"webUrl": "https://x/d1"}

    async def cite_both() -> None:
        rb2.cite_document("d1", "Pierwszy", metadata=shared)
        shared["webUrl"] = "https://x/d2"
        rb2.cite_document("d2", "Drugi", metadata=shared)

    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": Scripted([cite_both, _answer("done", "m1")])}):
        wire = await _run(runtime, "shared")

    assert [s.value["metadata"]["webUrl"] for s in _sources(wire)] == ["https://x/d1", "https://x/d2"]


async def test_a_blank_assistant_message_id_costs_the_sources_not_the_turn(db_factory, caplog) -> None:
    """A citation must never break an answer: the cards are lost, the turn is not."""

    async def tool() -> None:
        rb2.cite_document("d1", "Polityka urlopowa")

    blank = [
        TextMessageStartEvent(message_id="", role="assistant"),
        TextMessageContentEvent(message_id="", delta="done"),
        TextMessageEndEvent(message_id=""),
    ]
    runtime = AgentRuntime()
    with caplog.at_level(logging.WARNING):
        async with runtime.lifespan(db_factory, {"tooling": Scripted([tool, blank])}):
            wire = await _run(runtime, "blankid")

    labels = [_label(event) for event in wire]
    assert "RUN_ERROR" not in labels
    assert labels[-1] == "RUN_FINISHED"
    assert _sources(wire) == []
    assert "document source" in caplog.text.lower()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_metadata_that_json_cannot_represent_is_refused(value: float) -> None:
    """`json.dumps` accepts these by default and they reach the wire as null."""
    with pytest.raises(ValueError):
        rb2.cite_document("d1", "Polityka urlopowa", metadata={"score": value})


async def test_an_assistant_message_with_a_blank_id_and_nothing_cited_says_nothing(db_factory, caplog) -> None:
    """Dropping nothing is not worth a warning."""
    runtime = AgentRuntime()
    blank = [TextMessageStartEvent(message_id="", role="assistant"), TextMessageEndEvent(message_id="")]
    with caplog.at_level(logging.WARNING):
        async with runtime.lifespan(db_factory, {"tooling": Scripted([blank])}):
            await _run(runtime, "quiet")

    assert "document source" not in caplog.text.lower()


async def test_an_answer_after_the_run_finished_carries_no_sources(db_factory, caplog) -> None:
    """Citations follow the outbox's rule, not the adapter's."""

    async def tool() -> None:
        rb2.cite_document("d1", "Polityka urlopowa")

    late = Scripted(
        [tool, [RunFinishedEvent(thread_id="late", run_id="run-late")], _answer("done", "m1")],
        finish=False,
    )
    runtime = AgentRuntime()
    with caplog.at_level(logging.WARNING):
        async with runtime.lifespan(db_factory, {"tooling": late}):
            wire = await _run(runtime, "late")

    assert _sources(wire) == []
    assert "the run had already finished" in caplog.text


@pytest.mark.parametrize("key", [True, 1, 2.5, None])
def test_metadata_with_a_key_json_cannot_keep_is_refused(key: object) -> None:
    """`json.dumps` coerces these to strings, silently merging entries that collide."""
    with pytest.raises(ValueError):
        rb2.cite_document("d1", "Polityka urlopowa", metadata={key: "a", str(key).lower(): "b"})


def test_a_non_string_key_is_refused_inside_a_nested_structure() -> None:
    with pytest.raises(ValueError):
        rb2.cite_document("d1", "Polityka urlopowa", metadata={"pages": [{"hits": {7: "siódma"}}]})


def test_metadata_too_deep_for_json_is_refused_as_a_value_error() -> None:
    """`json.dumps` gives up near 992 levels; the contract promises ValueError, not RecursionError."""
    deep: Any = {"leaf": 1}
    for _ in range(2000):
        deep = {"k": deep}
    with pytest.raises(ValueError):
        rb2.cite_document("d1", "Polityka urlopowa", metadata=deep)


def test_cite_document_outside_a_turn_returns_false(caplog) -> None:
    """The same tool runs unchanged in a script or a test."""
    with caplog.at_level(logging.WARNING):
        assert rb2.cite_document("d1", "Polityka urlopowa") is False
    assert "cite_document" in caplog.text


@pytest.mark.parametrize(
    ("document_id", "title"),
    [("", "Tytuł"), ("   ", "Tytuł"), ("d1", ""), ("d1", "   ")],
)
def test_cite_document_refuses_blank_identifiers(document_id: str, title: str) -> None:
    """A blank source is a bug, not a no-op."""
    with pytest.raises(ValueError):
        rb2.cite_document(document_id, title)
