"""``rb2.testing.TestClient``: offline conversations with an application, on temporary storage.

The agents are stub adapters, as in ``test_serve_api.py``, so a turn runs the whole runtime
pipeline (admission, memory, record, replay) without any SDK, network or sign-in.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import rb2
from ag_ui.core import (
    Interrupt,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.channel import Channel
from rb2.core.extension import Extension
from rb2.testing import Reply, TestClient, TurnFailed

_STAMP = MemoryStamp(sdk="stub", version="1")


class Echo:
    """Answers ``echo: <text>`` and keeps a turn counter as its memory."""

    sdk = "echo"

    def __init__(self, sdk: str = "echo") -> None:
        self.sdk = sdk
        self.seen_memory: list[bytes | None] = []

    async def stream(self, ctx):
        self.seen_memory.append(ctx.memory)
        text = ctx.user_text or ""
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="echo: ")
        yield TextMessageContentEvent(message_id="m1", delta=text)
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"turn": len(self.seen_memory)}]).encode(), stamp=_STAMP)
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


class Confirm:
    """Stops for a confirmation on a new message; on a resume, says what it was told."""

    sdk = "confirm"

    def __init__(self) -> None:
        self.resumes: list[list[dict]] = []

    async def stream(self, ctx):
        run = ctx.run_input
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=run.run_id)
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STAMP)
        if run.resume:
            self.resumes.append([entry.model_dump() for entry in run.resume])
            approved = all(isinstance(e.payload, dict) and e.payload.get("approved") for e in run.resume)
            yield TextMessageStartEvent(message_id="m2", role="assistant")
            yield TextMessageContentEvent(message_id="m2", delta="done" if approved else "skipped")
            yield TextMessageEndEvent(message_id="m2")
            yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=run.run_id)
            return
        interrupt = Interrupt(id="conf-1", reason="confirmation", message="Delete the file?")
        yield RunFinishedEvent(
            thread_id=ctx.conversation_id,
            run_id=run.run_id,
            outcome=RunFinishedInterruptOutcome(interrupts=[interrupt]),
        )


class Broken:
    sdk = "broken"

    async def stream(self, ctx):
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        raise RuntimeError("stub exploded")


def _app(*adapters) -> rb2.RagbitsApp:
    app = rb2.create_app()
    for adapter in adapters:
        app.add_adapter(adapter)
    return app


async def test_send_records_a_conversation_and_continues_it(monkeypatch):
    # The client never needs the process-wide escape hatch, and never sets it.
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    echo = Echo()
    async with TestClient(_app(echo)) as client:
        first = await client.send("hi")
        assert isinstance(first, Reply)
        assert first.finished and first.error is None
        assert first.types == [
            "RUN_STARTED",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_FINISHED",
        ]
        assert first.text == "echo: hi"
        assert first.messages == ["echo: hi"]

        second = await client.send("again", conversation_id=first.conversation_id)
        assert second.conversation_id == first.conversation_id
        assert second.text == "echo: again"
        # The second turn ran on the first turn's memory, read back from the record.
        assert echo.seen_memory[0] is None
        assert json.loads(echo.seen_memory[1]) == [{"turn": 1}]

        record = await client.replay(first.conversation_id)
        assert record is not None and record["owned"] is True
        assert [turn["user"]["content"] for turn in record["turns"]] == ["hi", "again"]

        listed = await client.conversations()
        assert [row["conversation_id"] for row in listed] == [first.conversation_id]
    assert "RAGBITS_AUTH_DISABLED" not in os.environ


async def test_storage_is_temporary_and_removed_on_exit():
    async with TestClient(_app(Echo())) as client:
        await client.send("hi")
        path = Path(client.runtime.db.path)
        assert path.exists()
    assert not path.exists()
    with pytest.raises(RuntimeError, match="not open"):
        client.runtime  # noqa: B018


async def test_a_kept_database_reopens_and_users_stay_apart(tmp_path):
    database = tmp_path / "kept.redb"
    app = _app(Echo())
    async with TestClient(app, user_id="alice", database=database) as alice:
        started = await alice.send("mine")
    assert database.exists()

    async with TestClient(app, user_id="alice", database=database) as alice_again:
        record = await alice_again.replay(started.conversation_id)
        assert record is not None and len(record["turns"]) == 1

    async with TestClient(app, user_id="bob", database=database) as bob:
        assert await bob.replay(started.conversation_id) is None
        assert await bob.conversations() == []
        refused = await bob.send("let me in", conversation_id=started.conversation_id)
        assert refused.error is not None and refused.error.code == "not_found"
        with pytest.raises(TurnFailed) as failed:
            refused.raise_for_error()
        assert failed.value.code == "not_found"


async def test_resume_answers_the_pending_interrupt():
    confirm = Confirm()
    async with TestClient(_app(confirm)) as client:
        asked = await client.send("delete the file")
        assert asked.finished
        assert [interrupt.id for interrupt in asked.interrupts] == ["conf-1"]

        answered = await client.resume(approved=False)
        assert answered.conversation_id == asked.conversation_id
        assert answered.text == "skipped"
        assert answered.interrupts == []
        assert confirm.resumes == [[{"interrupt_id": "conf-1", "status": "resolved", "payload": {"approved": False}}]]

        record = await client.replay(asked.conversation_id)
        assert len(record["turns"]) == 2
        assert record["turns"][1]["user"] is None  # a resume carries no new user message

        with pytest.raises(ValueError, match="no pending interrupt"):
            await client.resume(asked.conversation_id)


async def test_resume_takes_answers_and_reads_pending_interrupts_from_the_record(tmp_path):
    database = tmp_path / "resume.redb"
    confirm = Confirm()
    app = _app(confirm)
    async with TestClient(app, database=database) as first:
        asked = await first.send("delete the file")

    async with TestClient(app, database=database) as second:
        with pytest.raises(ValueError, match="not waiting on"):
            await second.resume(asked.conversation_id, answers={"other": {"approved": True}})
        done = await second.resume(asked.conversation_id, answers={"conf-1": {"approved": True}})
        assert done.text == "done"
    assert confirm.resumes[-1] == [{"interrupt_id": "conf-1", "status": "resolved", "payload": {"approved": True}}]


async def test_a_failed_turn_is_returned_with_its_error():
    async with TestClient(_app(Broken())) as client:
        reply = await client.send("hi")
        assert not reply.finished
        assert reply.error is not None
        with pytest.raises(TurnFailed):
            reply.raise_for_error()


async def test_adapters_replace_registrations_and_several_agents_need_a_name():
    app = _app(Echo(), Confirm())
    async with TestClient(app) as client:
        with pytest.raises(ValueError, match="agent="):
            await client.send("hi")
        reply = await client.send("hi", agent="echo")
        assert reply.text == "echo: hi"

    with pytest.raises(ValueError, match="not registered"):
        async with TestClient(app, agent="missing"):
            pass

    replacement = Echo(sdk="confirm")
    async with TestClient(app, adapters={"confirm": replacement}, agent="confirm") as client:
        await client.send("swapped")
        assert len(replacement.seen_memory) == 1


async def test_installed_extensions_and_channel_starts_stay_out():
    started: list[str] = []

    async def start(runtime) -> None:
        started.append("probe")

    app = _app(Echo()).use(Extension("probe", channel=Channel(start=start)))
    async with TestClient(app) as client:
        assert set(client.runtime.extensions) == {"probe"}
        assert (await client.send("hi")).finished
    assert started == []

    with pytest.raises(ValueError, match="not both"):
        TestClient(app, extensions={}, installed=True)
