"""Own the lifetime of an OpenAI Agents streaming run."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

from agents import RunResultStreaming
from agents.stream_events import StreamEvent


@asynccontextmanager
async def run_events(run: RunResultStreaming) -> AsyncIterator[AsyncIterator[StreamEvent]]:
    """Cancel the producer before closing its consumer, which can wait for the producer."""
    events = run.stream_events()
    try:
        yield events
    finally:
        if not run.is_complete:
            run.cancel()
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()


async def stream_run(run: RunResultStreaming) -> AsyncGenerator[StreamEvent | RunResultStreaming, None]:
    """Return from a regular agent function as ``stream_run(Runner.run_streamed(agent, items))``.

    Stream the SDK events, then give the adapter the completed run for memory and usage.
    """
    async with run_events(run) as events:
        async for event in events:
            yield event
    yield run
