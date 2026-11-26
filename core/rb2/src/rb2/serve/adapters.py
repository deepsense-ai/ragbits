"""Resolve application adapters and inject the conformance agent when requested."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator

from ag_ui.core import (
    BaseEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)

from rb2.config import load_env
from rb2.core.adapter import AgentAdapter, TurnContext

logger = logging.getLogger("serve")

#: The agent name a conformance run drives (contract/agent-image/v1.md, "The process"). Reserved:
#: a project registering this name has its registration replaced while the switch is on.
CONFORM_AGENT = "rb2.conform"

#: Turns :data:`CONFORM_AGENT` on. Set only by a conformance run — never by a launcher or a
#: provider, which the contract's environment table says in as many words.
CONFORM_ENV = "RAGBITS_CONFORM"

#: How long the conformance agent keeps a run open before ending it itself. A conformance run
#: interrupts it within a second; this is the backstop for one that died holding the stream, so a
#: container is never left generating forever because a pipeline was killed.
CONFORM_RUN_LIMIT_S = 120.0

#: How often it emits while it waits. Frequent enough that a runner can tell "streaming" from
#: "connected" in a fraction of a second, idle enough to cost nothing.
CONFORM_TICK_S = 0.05


def conform_enabled() -> bool:
    """Whether this process is being judged by a conformance run (:data:`CONFORM_ENV`)."""
    load_env()
    return os.getenv(CONFORM_ENV, "").lower() in ("1", "true", "yes")


class ConformAdapter:
    """The agent a conformance run interrupts.

    It exists so that ``ragbits-conform`` can have a turn in flight to send SIGTERM into, on an image
    whose own agents it knows nothing about and cannot pay for. It reaches no model, no tool and no
    stored data: the whole of it is a run that keeps streaming until something cancels it.
    """

    sdk = CONFORM_AGENT

    def __init__(self, limit_s: float = CONFORM_RUN_LIMIT_S, tick_s: float = CONFORM_TICK_S) -> None:
        self._limit_s = limit_s
        self._tick_s = tick_s

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._gen(ctx)

    async def _gen(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        thread_id, run_id = ctx.run_input.thread_id, ctx.run_input.run_id
        message_id = f"{run_id}-conform"
        yield RunStartedEvent(thread_id=thread_id, run_id=run_id)
        yield TextMessageStartEvent(message_id=message_id, role="assistant")
        deadline = time.monotonic() + self._limit_s
        while time.monotonic() < deadline:
            yield TextMessageContentEvent(message_id=message_id, delta="conform")
            await asyncio.sleep(self._tick_s)
        yield TextMessageEndEvent(message_id=message_id)
        yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)


def resolve_adapters(adapters: dict[str, AgentAdapter]) -> dict[str, AgentAdapter]:
    """The adapter registry an app actually serves: what it was given, plus the conformance agent
    while the switch is on.

    An empty registry stays empty apart from that switch.
    """
    resolved = dict(adapters)
    if conform_enabled():
        logger.info("%s is set: serving the conformance agent %r", CONFORM_ENV, CONFORM_AGENT)
        resolved[CONFORM_AGENT] = ConformAdapter()
    return resolved


__all__ = [
    "CONFORM_AGENT",
    "CONFORM_ENV",
    "CONFORM_RUN_LIMIT_S",
    "CONFORM_TICK_S",
    "ConformAdapter",
    "conform_enabled",
    "resolve_adapters",
]
