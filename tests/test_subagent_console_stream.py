"""The console's streamed sub-agent run (ADR 0252): the run's events as SSE frames while it runs.

``POST /api/console/subagents/{name}/stream`` answers the same envelope as ``/run``, but streams it: a
frame per inner AG-UI event as the sub-run emits it, then one ``result`` frame. Refusals (401, 413,
422, 404) are answered before anything streams. A caller that goes away cancels the run.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import uvicorn
from ag_ui.core import TextMessageContentEvent, TextMessageEndEvent, TextMessageStartEvent
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rb2.core.subagents import SubagentOutcome, declare_subagent
from rb2.serve.subagent_console import subagent_console_router

STREAM = "/api/console/subagents/{name}/stream"
SECRET = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD"


class Answer(BaseModel):
    text: str


class Driver:
    """A driver that says what it was asked, optionally waits on ``gate``, then answers or raises."""

    framework = "scripted"

    def __init__(self, *, gate: threading.Event | None = None, fail: bool = False, pause: float = 0.0) -> None:
        self.gate = gate
        self.fail = fail
        self.pause = pause
        self.started = threading.Event()
        self.cancelled = threading.Event()

    def accepts(self, agent: Any) -> bool:
        return True

    def output_type(self, agent: Any) -> Any:
        return Answer

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[Any]:
        self.started.set()
        try:
            yield TextMessageStartEvent(message_id="m1", role="assistant")
            yield TextMessageContentEvent(message_id="m1", delta=f"working on {prompt}")
            if self.gate is not None:
                while not self.gate.is_set():
                    await asyncio.sleep(0.01)
            if self.pause:
                await asyncio.sleep(self.pause)
            if self.fail:
                raise RuntimeError(f"upstream said no to {SECRET}")
            yield TextMessageEndEvent(message_id="m1")
            yield SubagentOutcome(Answer(text=f"done: {prompt}"))
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


def _app(driver: Driver) -> FastAPI:
    app = FastAPI()
    subagent = declare_subagent(object(), name="writer", description="Writes things.", driver=driver)
    app.include_router(subagent_console_router([subagent]))
    return app


def _frames(body: str) -> list[dict[str, Any]]:
    """The ``data`` payloads of a whole SSE body, comments skipped."""
    return [
        json.loads(line.removeprefix("data: "))
        for frame in body.split("\n\n")
        for line in frame.splitlines()
        if line.startswith("data: ")
    ]


@pytest.fixture
def driver() -> Driver:
    return Driver()


@pytest.fixture
def client(driver: Driver, launcher) -> TestClient:
    return TestClient(_app(driver))


# --- the stream ---------------------------------------------------------------------------------


def test_a_run_streams_its_events_then_its_result(client: TestClient, launcher) -> None:
    response = client.post(
        STREAM.format(name="writer"),
        json={"input": {"task": "a haiku"}, "invoked_by": "op@example.com"},
        headers=launcher.headers("subagents-run"),
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    frames = _frames(response.text)
    events = [frame["event"] for frame in frames[:-1]]
    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]
    assert events[2]["delta"] == "working on a haiku"
    assert events[-1]["result"] == {"text": "done: a haiku"}
    result = frames[-1]["result"]
    assert result["name"] == "writer"
    assert result["ok"] is True
    assert result["output"] == {"text": "done: a haiku"}
    assert isinstance(result["duration_ms"], int)
    assert "events" not in result


def test_a_failed_run_ends_with_a_screened_failure(launcher) -> None:
    client = TestClient(_app(Driver(fail=True)))

    response = client.post(
        STREAM.format(name="writer"), json={"input": {"task": "x"}}, headers=launcher.headers("subagents-run")
    )

    assert response.status_code == 200
    frames = _frames(response.text)
    assert frames[-2]["event"]["type"] == "RUN_ERROR"
    result = frames[-1]["result"]
    assert result["ok"] is False
    assert result["error"]["type"] == "RuntimeError"
    assert "upstream said no" in result["error"]["message"]
    assert SECRET not in response.text


def test_a_silent_run_keeps_the_stream_alive(launcher, monkeypatch) -> None:
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0.05")
    client = TestClient(_app(Driver(pause=0.3)))

    response = client.post(
        STREAM.format(name="writer"), json={"input": {"task": "x"}}, headers=launcher.headers("subagents-run")
    )

    assert ": keep-alive\n\n" in response.text
    assert _frames(response.text)[-1]["result"]["ok"] is True


# --- refusals, answered before anything streams --------------------------------------------------


def test_the_run_scope_is_required(client: TestClient, launcher) -> None:
    url = STREAM.format(name="writer")
    assert client.post(url, json={"input": {"task": "x"}}).status_code == 401
    assert (
        client.post(url, json={"input": {"task": "x"}}, headers=launcher.headers("subagents-read")).status_code == 401
    )


def test_an_unknown_sub_agent_is_404(client: TestClient, launcher) -> None:
    response = client.post(
        STREAM.format(name="nobody"), json={"input": {"task": "x"}}, headers=launcher.headers("subagents-run")
    )
    assert response.status_code == 404


def test_invalid_input_is_422_without_echoing_it(client: TestClient, driver: Driver, launcher) -> None:
    response = client.post(
        STREAM.format(name="writer"),
        json={"input": {"task": "x", "extra": SECRET}},
        headers=launcher.headers("subagents-run"),
    )
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert SECRET not in response.text
    assert not driver.started.is_set()

    malformed = client.post(STREAM.format(name="writer"), json={"input": []}, headers=launcher.headers("subagents-run"))
    assert malformed.status_code == 422


def test_an_oversized_body_is_413(client: TestClient, driver: Driver, launcher) -> None:
    response = client.post(
        STREAM.format(name="writer"),
        json={"input": {"task": "x" * (300 * 1024)}},
        headers=launcher.headers("subagents-run"),
    )
    assert response.status_code == 413
    assert not driver.started.is_set()


# --- over a real socket: live frames, and a caller that leaves -----------------------------------


@contextmanager
def _serving(app: FastAPI) -> Iterator[tuple[str, int]]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    address = listener.getsockname()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        yield address
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()


def _request(address: tuple[str, int], headers: dict[str, str]) -> socket.socket:
    body = json.dumps({"input": {"task": "a haiku"}}).encode()
    head = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    caller = socket.create_connection(address, timeout=3)
    caller.sendall(
        f"POST {STREAM.format(name='writer')} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        f"{head}Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    return caller


def _read_until(caller: socket.socket, needle: bytes) -> bytes:
    received = b""
    while needle not in received:
        chunk = caller.recv(4096)
        assert chunk, f"stream closed before {needle!r}: {received!r}"
        received += chunk
    return received


def test_events_arrive_while_the_run_is_still_running(launcher) -> None:
    gate = threading.Event()
    driver = Driver(gate=gate)
    with _serving(_app(driver)) as address:
        with _request(address, launcher.headers("subagents-run")) as caller:
            early = _read_until(caller, b"working on a haiku")
            # The run is parked on the gate: its first events are on the wire, its result is not.
            assert b'"result"' not in early.split(b"working on a haiku")[0]
            assert b'"ok"' not in early
            gate.set()
            rest = _read_until(caller, b'"ok":true')
    assert b"RUN_FINISHED" in early + rest


def test_a_caller_that_leaves_cancels_the_run(launcher) -> None:
    driver = Driver(gate=threading.Event())  # never opened: the run waits until it is cancelled
    with _serving(_app(driver)) as address:
        with _request(address, launcher.headers("subagents-run")) as caller:
            _read_until(caller, b"working on a haiku")
        assert driver.cancelled.wait(3), "the run outlived its caller"
