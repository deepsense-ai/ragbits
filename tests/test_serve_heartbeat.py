"""The web channel's SSE heartbeat: a comment while the turn is silent, silence while it flows.

An agent turn is one ``text/event-stream`` response that can go minutes without a byte while a
model call or a tool is in flight; every idle hop on the path (a load balancer, an ingress, a CDN)
eventually closes a silent response, and the launcher reads that close as a disconnect — which
cancels the run (ADR 0013). The heartbeat is the web channel's answer: an SSE *comment* every
``RAGBITS_SSE_HEARTBEAT_S`` of silence. A comment, deliberately: it is not an AG-UI event, so the
event log stays a pure fold of real events and the frontend's parser drops it unread.

Tested at the ``relay_turn`` seam with a scripted handle, because the property under test is
*timing between frames*, which the HTTP TestClient neither exposes nor keeps stable.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable

import pytest
from ag_ui.core import RunAgentInput, RunStartedEvent, TextMessageContentEvent
from rb2.core.principal import Principal
from rb2.serve.agui import relay_turn

HEARTBEAT = ": keep-alive\n\n"

_PRINCIPAL = Principal(user_id="u-hb", tenant_key="t-hb", anonymous=True)


def _payload(conversation: str = "conv-hb") -> RunAgentInput:
    return RunAgentInput(
        thread_id=conversation,
        run_id="run-1",
        messages=[],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )


class _ScriptedHandle:
    """A ``TurnHandle`` stand-in: waits each step's delay, yields its event, then ends."""

    def __init__(self, script: list[tuple[float, object]]) -> None:
        self._script = list(script)
        self.cancelled = False

    def __aiter__(self) -> _ScriptedHandle:
        return self

    async def __anext__(self) -> object:
        if not self._script:
            raise StopAsyncIteration
        delay, event = self._script.pop(0)
        await asyncio.sleep(delay)
        return event

    def cancel(self) -> None:
        self.cancelled = True


class _Runtime:
    """Only what ``relay_turn`` asks of a runtime: ``run_turn`` answering a handle."""

    def __init__(self, handle: _ScriptedHandle) -> None:
        self.handle = handle

    async def run_turn(
        self, principal: Principal, payload: RunAgentInput, *, channel: str, on_wait: Callable[[], None] | None = None
    ) -> _ScriptedHandle:
        return self.handle


async def _collect(handle: _ScriptedHandle) -> list[str]:
    return [chunk async for chunk in relay_turn(_Runtime(handle), _payload(), _PRINCIPAL)]


async def test_a_silent_turn_gets_keep_alives_and_the_event_still_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0.05")
    event = RunStartedEvent(thread_id="conv-hb", run_id="run-1")

    chunks = await _collect(_ScriptedHandle([(0.18, event)]))

    comments = [chunk for chunk in chunks if chunk.startswith(":")]
    assert len(comments) >= 2, f"0.18s of silence at a 0.05s beat should tick more than once, got {chunks!r}"
    assert all(chunk == HEARTBEAT for chunk in comments), "an SSE comment is a colon line ended by a blank line"
    assert chunks[-1].startswith("data:") and "RUN_STARTED" in chunks[-1], "the real event still arrives, last"
    assert chunks.index(chunks[-1]) > chunks.index(comments[0]), "the silence — and its heartbeats — came first"


async def test_a_flowing_stream_carries_no_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not a fixed clock: while real frames flow, injecting comments would be pure noise."""
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0.2")
    ticks: list[tuple[float, object]] = [
        (0.01, TextMessageContentEvent(message_id="m1", delta=f"word-{i}")) for i in range(5)
    ]

    chunks = await _collect(_ScriptedHandle([(0.01, RunStartedEvent(thread_id="conv-hb", run_id="run-1")), *ticks]))

    assert not [chunk for chunk in chunks if chunk.startswith(":")]
    assert len(chunks) == 6


async def test_zero_disables_the_heartbeat_entirely(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0")

    chunks = await _collect(_ScriptedHandle([(0.12, RunStartedEvent(thread_id="conv-hb", run_id="run-1"))]))

    assert not [chunk for chunk in chunks if chunk.startswith(":")]
    assert len(chunks) == 1


async def test_a_disconnect_mid_silence_still_cancels_the_turn_and_leaks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task's own constraint: the heartbeat must never keep a cancelled stream alive. A client
    disconnect cancels the consuming task at whatever await the generator is suspended in — with a
    heartbeat that await is the wait-for-next-frame — and the teardown must still reach
    ``handle.cancel()`` (ADR 0013) and leave no orphaned pull behind."""
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0.05")
    handle = _ScriptedHandle([(3600.0, RunStartedEvent(thread_id="conv-hb", run_id="run-1"))])
    seen: list[str] = []

    async def consume() -> None:
        async for chunk in relay_turn(_Runtime(handle), _payload(), _PRINCIPAL):
            seen.append(chunk)

    consumer = asyncio.create_task(consume())
    deadline = time.monotonic() + 5.0
    while not seen:  # the stream is demonstrably alive (a heartbeat arrived) before we drop it
        if time.monotonic() > deadline:
            consumer.cancel()
            pytest.fail("no heartbeat arrived within 5s of pure silence — nothing kept the stream alive")
        await asyncio.sleep(0.01)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert handle.cancelled, "the disconnect never reached handle.cancel() — the run would keep burning tokens"
    await asyncio.sleep(0)
    leaked = [task for task in asyncio.all_tasks() if task is not asyncio.current_task() and not task.done()]
    assert not leaked, f"the heartbeat left work behind: {leaked!r}"


@pytest.mark.parametrize("spec_version", ["2.0", "2.4"])
async def test_a_disconnect_closes_the_stream_without_waiting_for_the_garbage_collector(spec_version: str) -> None:
    """Starlette leaves a disconnected response's iterator to the garbage collector; the web channel
    closes it, so ``relay_turn``'s ``finally`` cancels the turn at once on every Python version.

    Before ASGI 2.4 the server reports the disconnect on ``receive``; from 2.4 on, ``send`` raises.
    """
    from rb2.serve.agui import ClosingStreamingResponse
    from starlette.requests import ClientDisconnect

    closed = asyncio.Event()

    async def frames():
        try:
            while True:
                yield "data: {}\n\n"
        finally:
            closed.set()

    stream = frames()  # held here, so only an explicit close can run the finally
    stalled = asyncio.Event()
    leave = asyncio.Event()

    async def receive():
        await leave.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            stalled.set()
            await leave.wait()  # a client that stopped reading, then went away
            if spec_version == "2.4":
                raise OSError("connection lost")
            await asyncio.Event().wait()

    response = ClosingStreamingResponse(stream, media_type="text/event-stream")
    scope = {"type": "http", "asgi": {"spec_version": spec_version}}
    task = asyncio.create_task(response(scope, receive, send))
    await asyncio.wait_for(stalled.wait(), timeout=2)
    leave.set()
    with contextlib.suppress(ClientDisconnect):
        await asyncio.wait_for(task, timeout=2)

    assert closed.is_set()
