"""An application's sub-agents in the launcher console (ADR 0244): listed, and run by an operator.

Every sub-agent the application registered with ``RagbitsApp.subagent`` is listed; nothing else is
needed to make one visible. Two launcher-only routes, relayed by the launcher under the operator's
console permissions (``admin:subagents:read`` / ``admin:subagents:run``):

    GET  /api/console/subagents             every registered sub-agent: name, label, description,
                                            framework, input and output schemas.
    POST /api/console/subagents/{name}/run  ``{"input": {...}, "invoked_by": str?}`` — run one.

A run happens outside any conversation, so nothing streams and nothing is billed to a turn: the
sub-run's events are captured and answered with its output, ``{ok, output, events, duration_ms}``.
Invalid input answers ``422``; a sub-agent that raises answers ``200`` with ``ok: false`` and the
exception, credential-screened — the operator is there to see why it failed. ``invoked_by`` is
stamped by the launcher from the operator's session, never by the browser.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from rb2.core.redaction import redact_value
from rb2.core.subagents import SubagentDeclaration, capture_subagent_events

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


def subagent_console_router(subagents: Sequence[SubagentDeclaration]) -> APIRouter:
    """The console's list and run routes over ``subagents``, launcher-only. Served with none, as an empty list."""
    by_name = {subagent.name: subagent for subagent in subagents}
    router = APIRouter(prefix=PREFIX, tags=["console"])

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_SUBAGENTS_READ))])
    async def list_subagents() -> JSONResponse:
        return _no_store({"subagents": [subagent.wire() for subagent in by_name.values()]})

    @router.post("/{name}/run", dependencies=[Depends(launcher_only(SCOPE_SUBAGENTS_RUN))])
    async def run_subagent(name: str, request: Request) -> JSONResponse:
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
        started = time.perf_counter()
        with capture_subagent_events() as events:
            try:
                output = await subagent.run(value)
            except Exception as exc:
                logger.warning("Console run of sub-agent %s failed", name, exc_info=exc)
                message, _ = redact_value(str(exc))
                return _no_store(
                    {
                        "name": name,
                        "ok": False,
                        "error": {"type": type(exc).__name__, "message": message},
                        "events": events,
                        "duration_ms": _ms(started),
                    }
                )
        return _no_store(
            {
                "name": name,
                "ok": True,
                "output": _JSON.dump_python(output, mode="json", fallback=repr),
                "events": events,
                "duration_ms": _ms(started),
            }
        )

    return router


__all__ = ["PREFIX", "SCOPE_SUBAGENTS_READ", "SCOPE_SUBAGENTS_RUN", "subagent_console_router"]
