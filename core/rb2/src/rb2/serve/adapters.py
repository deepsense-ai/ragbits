"""Resolve application registries and inject the conformance agent when requested.

Demo SDK construction lives in :mod:`rb2.demo`. ``build_adapters`` and
``default_adapters`` retain the legacy bare-factory behavior for existing callers.
Application-owned registries never acquire demo agents merely because an SDK is installed.
"""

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


def resolve_adapters(adapters: dict[str, AgentAdapter] | None) -> dict[str, AgentAdapter]:
    """The adapter registry an app actually serves: what it was given (or the default fill), plus
    the conformance agent while the switch is on.

    Every path into the server lands here — an explicit ``adapters=``, a ``RagbitsApp``'s
    ``init_agent`` registry, the demo fill — which is why the conformance agent is merged at this
    point and not inside :func:`default_adapters`: a project that registers its own agents never
    reaches that function, and it is exactly the kind of project a conformance run judges.
    """
    resolved = dict(adapters) if adapters is not None else default_adapters()
    if conform_enabled():
        logger.info("%s is set: serving the conformance agent %r", CONFORM_ENV, CONFORM_AGENT)
        resolved[CONFORM_AGENT] = ConformAdapter()
    return resolved


def build_adapters() -> dict[str, AgentAdapter]:
    """Compatibility wrapper for :func:`rb2.demo.build_adapters`.

    New demo composition should import that explicit entrypoint. Application-owned
    registries remain independent of the installed demo SDK distributions.
    """
    from rb2.demo import build_adapters as build_demo_adapters

    return build_demo_adapters()


def default_adapters() -> dict[str, AgentAdapter]:
    """Legacy global-registry fallback, retained for callers of this exported helper.

    Application-owned registries do not use this fallback: an empty ``RagbitsApp`` serves no
    agents. Direct callers get ``init_agent`` registrations, or the installed demo adapters.
    """
    from rb2.core.registration import build_registered_adapters, registered_agents

    if registered_agents():
        return build_registered_adapters()
    return build_adapters()


__all__ = [
    "CONFORM_AGENT",
    "CONFORM_ENV",
    "CONFORM_RUN_LIMIT_S",
    "CONFORM_TICK_S",
    "ConformAdapter",
    "build_adapters",
    "conform_enabled",
    "default_adapters",
    "resolve_adapters",
]
