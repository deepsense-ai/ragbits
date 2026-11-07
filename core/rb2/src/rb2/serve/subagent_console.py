"""An application's sub-agents in the launcher console (ADR 0244): listed, and run by an operator.

Every sub-agent the application registered with ``RagbitsApp.subagent`` is listed; nothing else is
needed to make one visible. Launcher-only routes, relayed by the launcher under the operator's
console permissions (``admin:subagents:read`` / ``admin:subagents:run``):

    GET  /api/console/subagents                every registered sub-agent: name, label, description,
                                               framework, input and output schemas.
    POST /api/console/subagents/{name}/run     ``{"input": {...}, "invoked_by": str?}`` — run one and
                                               answer once, with its output and captured events.
    POST /api/console/subagents/{name}/stream  the same body — run one and stream it (ADR 0252).

A run happens outside any conversation, so nothing is billed to a turn. ``/run`` captures the
sub-run's events and answers with its output, ``{ok, output, events, duration_ms}``. ``/stream``
answers ``text/event-stream``: one ``data: {"event": ...}`` frame per inner event as it happens, a
keep-alive comment while the run is silent, and one last ``data: {"result": ...}`` frame — the same
envelope without ``events``. Invalid input answers ``422`` (an oversized body ``413``, an unknown
sub-agent ``404``) before anything streams; a sub-agent that raises answers ``ok: false`` with the
exception, credential-screened — the operator is there to see why it failed. A caller that goes away
mid-stream cancels the run. ``invoked_by`` is stamped by the launcher from the operator's session,
never by the browser.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from rb2.core.config import sse_heartbeat_s
from rb2.core.redaction import redact_value
from rb2.core.subagents import SubagentDeclaration, capture_subagent_events, forward_subagent_events

from .agui import SSE_KEEP_ALIVE, ClosingStreamingResponse
from .launcher import launcher_only
from .tool_console import BODY_MAX, _bounded_body, _errors, _ms, _no_store

logger = logging.getLogger(__name__)

PREFIX = "/api/console/subagents"

#: Launcher token scopes: listing the sub-agents, and running one.
SCOPE_SUBAGENTS_READ = "subagents-read"
SCOPE_SUBAGENTS_RUN = "subagents-run"

_JSON: TypeAdapter[Any] = TypeAdapter(Any)


class SubagentRun(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)
    invoked_by: str | None = Field(default=None, max_length=320)


def _failure(exc: Exception) -> dict[str, str]:
    message, _ = redact_value(str(exc))
    return {"type": type(exc).__name__, "message": message}


def _output(output: Any) -> Any:
    return _JSON.dump_python(output, mode="json", fallback=repr)


def _frame(payload: dict[str, Any]) -> str:
    """One SSE frame. ``json.dumps`` escapes every line break, so the payload is one ``data:`` line."""
    return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


async def _stream_run(subagent: SubagentDeclaration, value: BaseModel) -> AsyncIterator[str]:
    """Run ``subagent`` on ``value`` and yield its inner events as SSE frames, then its result.

    The run lives on its own task and reaches this generator through a queue, as a turn reaches
    ``relay_turn`` (ADR 0013): a disconnect cancels this generator, which cancels the run without
    awaiting its teardown on a cancelled stack. The queue is unbounded — an event is never dropped
    or made to wait — so a slow reader holds at most the run's events, which ``/run`` holds anyway.
    """
    loop = asyncio.get_running_loop()
    frames: asyncio.Queue[str | None] = asyncio.Queue()

    def push(frame: str | None) -> None:
        # The sink is called wherever the sub-run emits, a sync tool's worker thread included.
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is loop:
            frames.put_nowait(frame)
        else:
            loop.call_soon_threadsafe(frames.put_nowait, frame)

    started = time.perf_counter()

    async def drive() -> None:
        try:
            try:
                with forward_subagent_events(lambda event: push(_frame({"event": event}))):
                    output = await subagent.run(value)
                result: dict[str, Any] = {"ok": True, "output": _output(output)}
            except Exception as exc:
                logger.warning("Console run of sub-agent %s failed", subagent.name, exc_info=exc)
                result = {"ok": False, "error": _failure(exc)}
            push(_frame({"result": {"name": subagent.name, **result, "duration_ms": _ms(started)}}))
        finally:
            push(None)

    task = asyncio.ensure_future(drive())
    interval = sse_heartbeat_s() or None
    try:
        while True:
            try:
                frame = await asyncio.wait_for(frames.get(), interval)
            except asyncio.TimeoutError:
                yield SSE_KEEP_ALIVE
                continue
            if frame is None:
                return
            yield frame
    finally:
        if not task.done():
            logger.info("Console run of sub-agent %s abandoned by its caller; cancelling it", subagent.name)
            task.cancel()


def subagent_console_router(subagents: Sequence[SubagentDeclaration]) -> APIRouter:
    """The console's list and run routes over ``subagents``, launcher-only. Served with none, as an empty list."""
    by_name = {subagent.name: subagent for subagent in subagents}
    router = APIRouter(prefix=PREFIX, tags=["console"])

    async def admit(name: str, request: Request) -> tuple[SubagentDeclaration, BaseModel] | JSONResponse:
        """The sub-agent and its validated input, or the refusal: ``413``, ``422`` or ``404``."""
        body = await _bounded_body(request)
        if body is None:
            return _no_store({"detail": f"Request body exceeds {BODY_MAX} bytes"}, 413)
        try:
            call = SubagentRun.model_validate_json(body or b"{}")
        except ValidationError as exc:
            return _no_store({"detail": _errors(exc)}, 422)
        subagent = by_name.get(name)
        if subagent is None:
            raise HTTPException(status_code=404, detail="no such sub-agent")
        try:
            value = subagent.validate_input(call.input)
        except ValidationError as exc:
            return _no_store({"detail": _errors(exc)}, 422)
        logger.info("Console run of sub-agent %s by %s", name, call.invoked_by or "an unnamed operator")
        return subagent, value

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_SUBAGENTS_READ))])
    async def list_subagents() -> JSONResponse:
        return _no_store({"subagents": [subagent.wire() for subagent in by_name.values()]})

    @router.post("/{name}/run", dependencies=[Depends(launcher_only(SCOPE_SUBAGENTS_RUN))])
    async def run_subagent(name: str, request: Request) -> JSONResponse:
        admitted = await admit(name, request)
        if isinstance(admitted, JSONResponse):
            return admitted
        subagent, value = admitted
        started = time.perf_counter()
        with capture_subagent_events() as events:
            try:
                output = await subagent.run(value)
            except Exception as exc:
                logger.warning("Console run of sub-agent %s failed", name, exc_info=exc)
                return _no_store(
                    {
                        "name": name,
                        "ok": False,
                        "error": _failure(exc),
                        "events": events,
                        "duration_ms": _ms(started),
                    }
                )
        return _no_store(
            {"name": name, "ok": True, "output": _output(output), "events": events, "duration_ms": _ms(started)}
        )

    @router.post("/{name}/stream", dependencies=[Depends(launcher_only(SCOPE_SUBAGENTS_RUN))], response_model=None)
    async def stream_subagent(name: str, request: Request) -> JSONResponse | ClosingStreamingResponse:
        admitted = await admit(name, request)
        if isinstance(admitted, JSONResponse):
            return admitted
        subagent, value = admitted
        return ClosingStreamingResponse(
            _stream_run(subagent, value),
            media_type="text/event-stream",
            # No cache may keep a run, and no proxy may hold its frames back to batch them.
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return router


__all__ = ["PREFIX", "SCOPE_SUBAGENTS_READ", "SCOPE_SUBAGENTS_RUN", "subagent_console_router"]
