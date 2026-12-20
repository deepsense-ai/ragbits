"""``POST /agui`` — the AG-UI run endpoint over the runtime, served by every deployment.

AG-UI is the common interface: any client that speaks it — the web channel's host app, a widget on
a host page, a channel's own bridge, a script — starts a turn here. It is not a channel's route:
an application with no channel at all still serves it, beside ``/api/conversations`` and
``/blobs``.

What it owns: the ``RunAgentInput`` parse, the body cap, the per-principal turn cap and the
AG-UI→SSE encoding of the typed events :meth:`~rb2.core.runtime.AgentRuntime.run_turn` yields.
Client disconnect is this endpoint's trigger for ``TurnHandle.cancel()``; the
``conversation_busy`` and ``internal_error`` ``RUN_ERROR`` frames are rendered here from the
seam's typed outcomes, so the wire is unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import CustomEvent, RunAgentInput, RunErrorEvent
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from rb2.core.config import max_request_bytes, sse_heartbeat_s, turns_per_hour
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime, ConversationBusy, RuntimeClosing

from .identity import get_principal
from .limits import FixedWindowLimit, enforce_cap, principal_key

logger = logging.getLogger("serve")

#: The channel id a turn started over ``/agui`` is stamped with (``TurnContext.channel_id``,
#: persisted on the usage row). Still ``"web"``, the id this endpoint was stamped with while the
#: web channel served it: renaming the stamp would change what recorded turns mean.
AGUI_TURN_CHANNEL = "web"


#: The frame written while a turn is silent — an SSE *comment*, not an event: every SSE parser
#: (the frontend's included) drops a ``:``-prefixed line unread, and the event log — a pure fold of
#: real events — never hears of it. Its only audience is each hop's idle-timeout counter, which
#: reads any bytes at all as "this response is alive".
SSE_KEEP_ALIVE = ": keep-alive\n\n"
#: The CUSTOM event a turn's stream opens with while it waits for the previous turn of its
#: conversation to finish committing: ``{"reason": "previous_turn_saving"}``.
TURN_WAITING_EVENT = "ragbits.turn_waiting"


class ClosingStreamingResponse(StreamingResponse):
    """A ``StreamingResponse`` that closes its body iterator once the response ends, however it ends.

    Starlette leaves the iterator to the garbage collector when the client disconnects, so the
    generator's ``finally`` (which cancels the turn) runs whenever it is finalized —
    soon on some Python versions, much later on others. Closing it here stops the turn at once.
    """

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()


async def relay_turn(
    runtime: AgentRuntime, payload: RunAgentInput, principal: Principal, *, channel: str = AGUI_TURN_CHANNEL
) -> AsyncIterator[str]:
    """Encode one turn's typed events as SSE frames for the client — the HTTP half of
    the seam: AG-UI→SSE is this endpoint's business, the turn is the runtime's.

    The agent run lives on the runtime's producer task and reaches this generator only through
    the handle. That decoupling is what makes "stop" actually stop the agent:
    the UI's stop just aborts the browser fetch, so the *only* backend signal is the disconnect,
    on which Starlette cancels *this* generator inside an anyio cancel scope that re-delivers
    cancellation on every ``await``. An SDK's own teardown ``await`` (e.g. terminating the Claude
    CLI subprocess) run on this call stack would be re-cancelled before it completes, and the
    process would linger, burning tokens. ``handle.cancel()`` is a plain one-shot cancellation of
    the producer, whose teardown/persist awaits run to completion.
    """
    encoder = EventEncoder()
    interval = sse_heartbeat_s()
    # Admission may wait for the conversation's previous turn to finish committing. The
    # runtime says so once the caller is authorized — never before, which would tell anyone that a
    # save is in flight — and the writer sees "saving the previous reply" while the stream keeps
    # its heartbeat. A disconnect while waiting cancels the admission like any other turn.
    waiting = asyncio.Event()
    admission = asyncio.ensure_future(runtime.run_turn(principal, payload, channel=channel, on_wait=waiting.set))
    told = asyncio.ensure_future(waiting.wait())
    watch = {admission, told}
    admitted = False
    try:
        while not admission.done():
            done, _ = await asyncio.wait(watch, timeout=interval or None, return_when=asyncio.FIRST_COMPLETED)
            if told in done:
                watch = {admission}
                yield encoder.encode(CustomEvent(name=TURN_WAITING_EVENT, value={"reason": "previous_turn_saving"}))
            elif not done:
                yield SSE_KEEP_ALIVE
        admitted = True
    finally:
        told.cancel()
        if not admitted:
            # The client left while the turn was being admitted. One still waiting is cancelled;
            # one admitted in the same instant — while this generator sat at a yield — has a handle
            # nobody will read, and it must be stopped like any other abandoned turn.
            if not admission.done():
                admission.cancel()
            elif not admission.cancelled() and admission.exception() is None:
                admission.result().cancel()
    try:
        handle = admission.result()
    except ConversationBusy as busy:
        # The same wire the frontend has always read — the seam types it, the channel renders it.
        yield encoder.encode(RunErrorEvent(message=str(busy), code="conversation_busy"))
        return
    except RuntimeClosing:
        # A shutdown refusing the turn, not a failure of it: nothing to log, a code to retry on.
        yield encoder.encode(
            RunErrorEvent(message="The server is restarting — please send your message again.", code="server_closing")
        )
        return
    except Exception:
        # Pre-turn setup failed (the conversation lookup, the share check) — the seam raises,
        # the channel keeps its contract: a stream with one generic RUN_ERROR, never str(exc)
        # to the client (storage failures quote paths and refs).
        logger.exception("turn refused before it started (thread=%s)", payload.thread_id)
        yield encoder.encode(RunErrorEvent(message="internal error while running the turn", code="internal_error"))
        return
    # The heartbeat (RAGBITS_SSE_HEARTBEAT_S, 0 = off): while the turn writes nothing — a model
    # call, a tool in flight — emit SSE_KEEP_ALIVE so no idle hop on the path (ingress, CDN,
    # Cloudflare's 100 s) closes a healthy stream; a hop closing is a disconnect, and a disconnect
    # cancels the run. The pull is one task kept across timeouts and never cancelled by
    # them: TurnHandle.__anext__ advances the delivered-prefix counter before its await, so
    # cancelling a pull mid-flight would make "delivered" a matter of heartbeat timing rather than
    # of the consumer coming back (see _Delivery in rb2.core.runtime).
    pull: asyncio.Task | None = None
    try:
        while True:
            if pull is None:
                pull = asyncio.ensure_future(anext(handle))
            if interval:
                done, _ = await asyncio.wait({pull}, timeout=interval)
                if not done:
                    yield SSE_KEEP_ALIVE
                    continue
            try:
                event = await pull
            except StopAsyncIteration:
                break
            pull = None
            yield encoder.encode(event)
    finally:
        # If the client disconnected, the response closes this generator here. Cancel the turn so
        # the agent run is torn down (subprocess killed / stream aborted) and recorded as
        # cancelled — rather than running to completion server-side on a reply nobody will read.
        # A no-op when the turn already finished. The pending pull goes down with the stream —
        # the heartbeat must never keep a cancelled generator alive; one that finished in the
        # same instant has its outcome retrieved so nothing warns at garbage collection.
        if pull is not None and not pull.cancel() and not pull.cancelled():
            pull.exception()
        handle.cancel()


async def read_run_input(request: Request) -> RunAgentInput:
    """Read the ``/agui`` body by hand rather than as a typed parameter, for two reasons: FastAPI
    buffers a parameter body in full before the route runs, so only a manual ``request.stream()``
    read can cut off an oversized body at the cap (uvicorn itself imposes no limit — attachments
    make this the one endpoint with big legitimate bodies, so the cap lives here, not in
    middleware); and a malformed body must be the client's 422, not a bare 500."""
    limit = max_request_bytes()
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="request body too large")
    try:
        return RunAgentInput.model_validate_json(bytes(body))
    except ValidationError as exc:
        # errors() only — never the input body — so an attachment-laden payload isn't echoed.
        details = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors(include_url=False)]
        raise HTTPException(status_code=422, detail=details[:10]) from None


def agui_router(runtime: AgentRuntime) -> APIRouter:
    """``POST /agui`` over ``runtime`` — mounted by ``build_fastapi_app`` on every server."""
    router = APIRouter()
    # One window per set of routes, held for as long as they are mounted. It lives
    # in the closure rather than on `app.state` for the same reason as the login
    # throttle: a counter belongs to the thing it protects, and two apps built in one process
    # (every test that does) must not share one.
    turn_cap = FixedWindowLimit(turns_per_hour)

    # Document the manually bounded request body without asking FastAPI to buffer it.
    schema = RunAgentInput.model_json_schema(
        by_alias=True, ref_template="#/paths/~1agui/post/requestBody/content/application~1json/schema/$defs/{model}"
    )

    @router.post(
        "/agui",
        response_class=StreamingResponse,
        openapi_extra={"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}},
        responses={
            200: {"description": "AG-UI events", "content": {"text/event-stream": {"schema": {"type": "string"}}}},
            401: {"description": "Authentication required"},
            413: {"description": "Request body too large"},
            422: {"description": "Invalid RunAgentInput"},
            429: {"description": "Turn limit reached"},
        },
    )
    async def agui(request: Request, principal: Principal = Depends(get_principal)) -> StreamingResponse:
        # Ahead of reading the body: a turn is the priciest thing an authenticated caller can
        # ask for — a provider call the tenant pays for — and a refusal should cost neither the
        # upload nor the run. The cap counts *requests*; token-spend accounting over the turn
        # record is the more accurate shape and is deferred, not forgotten.
        enforce_cap(turn_cap, principal_key(principal), detail="too many turns started recently; try again later")
        payload = await read_run_input(request)
        return ClosingStreamingResponse(relay_turn(runtime, payload, principal), media_type="text/event-stream")

    return router


__all__ = [
    "AGUI_TURN_CHANNEL",
    "SSE_KEEP_ALIVE",
    "TURN_WAITING_EVENT",
    "ClosingStreamingResponse",
    "agui_router",
    "read_run_input",
    "relay_turn",
]
