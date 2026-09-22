"""Typed access to the one runtime owned by an HTTP host's lifespan."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rb2.core.runtime import AgentRuntime

if TYPE_CHECKING:
    from fastapi import FastAPI


def runtime_of(app: FastAPI) -> AgentRuntime:
    """Return the constructed runtime, including before startup for deferred composition."""
    lifecycle = getattr(app.state, "lifecycle", None)
    runtime = getattr(lifecycle, "runtime", None)
    if not isinstance(runtime, AgentRuntime):
        raise RuntimeError("This host has no Ragbits runtime")
    return runtime


def resources_of(app: FastAPI) -> AgentRuntime:
    """Return live typed resources; unstarted and closed hosts fail explicitly."""
    runtime = runtime_of(app)
    if not runtime.is_open:
        raise RuntimeError("Ragbits resources are unavailable outside the host lifespan")
    return runtime
