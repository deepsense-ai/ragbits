"""The write discipline on the serve path: no write transaction spans the agent run.

redb has ONE exclusive writer per file, so a write transaction held across the agent's stream
stalls *every other conversation's* persistence process-wide — a slowdown that scales with
concurrent users, or (when the writer is taken on the event-loop thread) a hard freeze. The rule
is stated in CLAUDE.md; nothing enforced it, so these tests do.

Three guards, cheapest first:

- ``test_no_write_transaction_is_open_while_the_agent_streams`` — structural, no timing: the
  adapter reads a live open-writer count mid-stream and it must be zero.
- ``test_a_second_conversation_commits_while_the_first_agent_streams`` — the consequence that
  actually matters to users, proven by ordering rather than by clock: conversation B commits a
  whole turn while A is parked mid-stream.
- ``test_a_blocking_extension_hook_trips_the_slow_writer_watchdog`` — the ``in_commit`` contract.
  A hook is a plain ``def``, so it *cannot* ``await`` inside the turn transaction; it can still
  make a **blocking** call, which the type system does not catch. The slow-writer watchdog is the
  only net under that mistake, so its warning is asserted here rather than left to whoever reads
  the log.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
import rb2.core.runtime as core_runtime
import rb2.db.database as ragbits_db_database
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import Extension, Turn
from rb2.core.hooks import TurnHooks
from rb2.db import Database
from rb2.history.tables import TURNS
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

#: Stamp for this file's stub adapters — the app records it, nothing asserts on it.
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")

# --- instrumentation -----------------------------------------------------------------------------


class WriterProbe:
    """Counts write transactions open right now, by wrapping ``Database.write_sync``.

    Thread-safe by construction rather than by lock: redb admits one writer at a time, so
    ``open_now`` is only ever moved between 0 and 1, and every mutation happens inside the
    exclusive writer.
    """

    def __init__(self) -> None:
        self.open_now = 0
        self.peak = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> WriterProbe:
        original = Database.write_sync

        def counting_write_sync(db_self, module_id=None, **kw):  # noqa: ANN001, ANN202 — patched method
            from contextlib import contextmanager

            @contextmanager
            def wrapper():
                with original(db_self, module_id, **kw) as view:
                    self.open_now += 1
                    self.peak = max(self.peak, self.open_now)
                    try:
                        yield view
                    finally:
                        self.open_now -= 1

            return wrapper()

        monkeypatch.setattr(Database, "write_sync", counting_write_sync)
        return self


# --- adapters ------------------------------------------------------------------------------------


class ObservingAdapter:
    """Records the open-writer count where a real adapter would be waiting on the model."""

    sdk = "observing"

    def __init__(self, probe: WriterProbe, park: asyncio.Event | None = None) -> None:
        self.probe = probe
        self.park = park
        self.writers_open_mid_stream: list[int] = []
        self.streaming = asyncio.Event()

    def stream(self, ctx):  # noqa: ANN001, ANN201 — adapter protocol
        return self._gen(ctx)

    async def _gen(self, ctx):  # noqa: ANN001, ANN202
        thread_id, run_id = ctx.run_input.thread_id, ctx.run_input.run_id
        yield RunStartedEvent(thread_id=thread_id, run_id=run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")

        # Exactly where a real adapter awaits the provider. Anything holding the writer here
        # holds it for the whole model call.
        self.streaming.set()
        self.writers_open_mid_stream.append(self.probe.open_now)
        if self.park is not None:
            await self.park.wait()
        else:
            await asyncio.sleep(0)

        yield TextMessageContentEvent(message_id="m1", delta="hello")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"turn": 1}]).encode(), stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
        ctx.provider, ctx.model = "observing", "observing-1"
        yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)


class BlockingHooks(TurnHooks):
    """An extension that makes a blocking call inside the turn transaction — the mistake
    ``in_commit``'s sync signature cannot prevent."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.ran = False

    def in_commit(self, ctx, txn, turn_index) -> None:  # noqa: ANN001 — hook protocol
        import time

        self.ran = True
        time.sleep(self.seconds)  # stands in for a blocking HTTP call to a classifier/webhook


# --- ASGI driver ---------------------------------------------------------------------------------


def _scope() -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/agui",
        "raw_path": b"/agui",
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 12345),
        "headers": [(b"content-type", b"application/json"), (b"host", b"test")],
    }


def _payload(conversation_id: str, agent: str) -> dict:
    return {
        "threadId": conversation_id,
        "runId": f"run-{conversation_id}",
        "messages": [{"id": f"u-{conversation_id}", "role": "user", "content": "hi"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent},
    }


async def _run_turn(app, conversation_id: str, agent: str) -> None:
    """Drive one POST /agui to completion over the raw ASGI interface (no disconnect)."""
    body = json.dumps(_payload(conversation_id, agent)).encode()
    sent = False

    async def receive() -> dict:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)  # never disconnects; the response completes on its own
        raise AssertionError("unreachable")

    async def send(message) -> None:  # noqa: ANN001 — ASGI protocol
        return None

    await app(_scope(), receive, send)


def _turn_rows(db: Database, tenant: str, conversation_id: str) -> list[dict]:
    with db.read() as view:
        return [row for _, row in view.prefix(TURNS, tenant, conversation_id)]


# --- tests ---------------------------------------------------------------------------------------


async def test_no_write_transaction_is_open_while_the_agent_streams(db_conn, tenant, monkeypatch):
    """The invariant itself, asserted without any reliance on wall-clock timing: at the point in
    the stream where a real adapter waits on the provider, no write transaction may be open.

    Turn-start registration and the end-of-turn persist both write *around* the run, so a
    correctly written path shows zero open writers here — and a peak of exactly one overall,
    since redb admits no more.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    probe = WriterProbe().install(monkeypatch)
    adapter = ObservingAdapter(probe)
    # `extensions={}` matters: the probe patches `Database.write_sync` on the CLASS, so it counts
    # every writer in the process, while the invariant below is about THIS TURN's writers. Left to
    # discover, the installed set boots rb2-connections, whose lifespan sweeps expired CSRF state
    # immediately at startup — one short `awrite` on a worker thread that can land exactly on the
    # observation point below. That made this test fail ~3 runs in 4 in the full suite and pass
    # alone, purely on thread-pool timing. Nothing here is under test but the serve turn path.
    app = build_fastapi_app(adapters={"observing": adapter}, db=db_conn, extensions={"web": WebChannel().extension()})

    async with app.router.lifespan_context(app):
        await _run_turn(app, "conv-solo", "observing")

    assert adapter.writers_open_mid_stream == [0], (
        "a write transaction was open while the agent was streaming — with redb's single writer "
        "that stalls every other conversation's persistence for the length of the model call"
    )
    assert probe.peak == 1  # the turn did write, and never nested a second writer
    assert len(_turn_rows(db_conn, tenant, "conv-solo")) == 1


async def test_a_second_conversation_commits_while_the_first_agent_streams(db_conn, tenant, monkeypatch):
    """The user-visible consequence, proven by ordering rather than by clock.

    Conversation A is parked exactly where it would be awaiting the model. While it sits there,
    conversation B must be able to run *and commit* a whole turn. If anything ever holds the
    writer across the agent run, B's persist blocks behind A and this test fails on the timeout
    instead of hanging forever.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    probe = WriterProbe().install(monkeypatch)
    park = asyncio.Event()
    parked = ObservingAdapter(probe, park=park)
    free = ObservingAdapter(probe)
    parked.sdk, free.sdk = "parked", "free"
    # Same reason as above: no unrelated extension background writers while the probe is armed.
    app = build_fastapi_app(
        adapters={"parked": parked, "free": free},
        db=db_conn,
        extensions={"web": WebChannel().extension()},
    )

    async with app.router.lifespan_context(app):
        a = asyncio.create_task(_run_turn(app, "conv-a", "parked"))
        await asyncio.wait_for(parked.streaming.wait(), timeout=5)

        # A is mid-stream. B must complete end to end regardless.
        await asyncio.wait_for(_run_turn(app, "conv-b", "free"), timeout=10)
        assert len(_turn_rows(db_conn, tenant, "conv-b")) == 1, "B did not commit while A was streaming"
        assert not a.done(), "A finished early — the test no longer proves anything about overlap"

        park.set()
        await asyncio.wait_for(a, timeout=10)

    assert len(_turn_rows(db_conn, tenant, "conv-a")) == 1


async def test_a_blocking_extension_hook_trips_the_slow_writer_watchdog(db_conn, tenant, monkeypatch, caplog):
    """``in_commit``'s sync signature stops an extension from ``await``-ing inside the turn
    transaction, but not from making a *blocking* call — the easier mistake of the two, and the
    one nothing in the type system catches.

    Two nets, and this asserts both. The db-level watchdog says the process's one writer was held
    too long, naming the file — true but not actionable, since it cannot see which of N installed
    extensions did it. The serve-level budget names the extension id. The turn still commits — a
    blocking hook is slow, not fatal, which is exactly why this needs a test rather than trusting
    someone to notice.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    # Keep the suite fast: shrink both thresholds instead of sleeping past their real defaults.
    monkeypatch.setattr(ragbits_db_database, "SLOW_WRITE_TXN_SECONDS", 0.05)
    monkeypatch.setattr(core_runtime, "IN_COMMIT_BUDGET_S", 0.05)
    hooks = BlockingHooks(seconds=0.2)
    app = build_fastapi_app(
        adapters={"observing": ObservingAdapter(WriterProbe())},
        db=db_conn,
        extensions={"web": WebChannel().extension(), "blocker": Extension(id="blocker", turn=Turn(hooks=hooks))},
    )

    with caplog.at_level(logging.WARNING):
        async with app.router.lifespan_context(app):
            await _run_turn(app, "conv-blocked", "observing")

    assert hooks.ran, "the in_commit hook never ran — the test proves nothing"
    assert len(_turn_rows(db_conn, tenant, "conv-blocked")) == 1  # slow, not fatal
    messages = [r.getMessage() for r in caplog.records]

    held = [m for m in messages if "write transaction held" in m]
    assert held, "a blocking in_commit hook held the writer with no slow-writer warning logged"
    assert "blocks every other write in the process" in held[0]

    attributed = [m for m in messages if "held the turn transaction" in m]
    assert attributed, "the stall was logged without naming the extension that caused it"
    assert "'blocker'" in attributed[0], attributed[0]
    assert "in_commit" in attributed[0]
