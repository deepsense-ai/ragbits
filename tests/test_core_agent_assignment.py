"""The agent-assignment seam (ADR 0268): one contributor may pin a new conversation's agent."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from ag_ui.core import BaseEvent, RunAgentInput, RunFinishedEvent, RunStartedEvent, UserMessage
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext
from rb2.core.assignment import AgentRequest, resolve_agent_assignment
from rb2.core.extension import Extension, Policy
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
from rb2.history.tables import CONVERSATIONS


class Named:
    def __init__(self, sdk: str) -> None:
        self.sdk = sdk
        self.served: list[str] = []

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        self.served.append(ctx.conversation_id)
        ctx.memory_outcome = NoMemory(NoMemoryReason.WITHHELD)
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


class Assigner:
    def __init__(self, answer: str | None | Exception = "variant") -> None:
        self.answer = answer
        self.requests: list[AgentRequest] = []

    async def assign(self, db: Database, request: AgentRequest) -> str | None:
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def turn(thread: str, agent: str | None = "base") -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread,
        run_id=f"run-{thread}-{len(thread)}",
        messages=[UserMessage(id=f"user-{thread}", content="hello")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": agent} if agent else {},
    )


OWNER = Principal("owner", "tenant")


async def _run(runtime: AgentRuntime, thread: str, agent: str | None = "base") -> None:
    _ = [event async for event in await runtime.run_turn(OWNER, turn(thread, agent), channel="web")]


def _runtime(assigner: Assigner, **kwargs) -> AgentRuntime:
    ext = Extension("experiments", policy=Policy(agent_assignment=lambda: assigner))
    return AgentRuntime(extensions={"experiments": ext}, **kwargs)


async def test_a_new_conversation_is_pinned_to_the_assigned_agent_and_stays_there(tmp_path: Path) -> None:
    assigner = Assigner()
    base, variant = Named("base"), Named("variant")
    runtime = _runtime(assigner)
    async with runtime.lifespan(lambda: Database.open(tmp_path / "a.redb"), {"base": base, "variant": variant}):
        await _run(runtime, "c1")
        assigner.answer = "base"  # a later answer cannot move a pinned conversation
        await _run(runtime, "c1")
        row = await runtime.db.aread(lambda view: view.get(CONVERSATIONS, ("tenant", "c1")))
    assert variant.served == ["c1", "c1"] and base.served == []
    assert row["sdk"] == "variant"
    assert len(assigner.requests) == 1
    request = assigner.requests[0]
    assert (request.requested, request.explicit, request.agents) == ("base", True, ("base", "variant"))
    assert (request.tenant_id, request.conversation_id, request.channel_id) == ("tenant", "c1", "web")


@pytest.mark.parametrize("answer", [None, "unregistered", RuntimeError("boom")])
async def test_an_unusable_answer_keeps_the_requested_agent(tmp_path: Path, answer) -> None:
    base, variant = Named("base"), Named("variant")
    runtime = _runtime(Assigner(answer))
    async with runtime.lifespan(lambda: Database.open(tmp_path / "b.redb"), {"base": base, "variant": variant}):
        await _run(runtime, "c1")
    assert base.served == ["c1"] and variant.served == []


async def test_a_slow_assigner_is_abandoned(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("rb2.core.runtime.ASSIGNMENT_TIMEOUT", 0.05)

    class Slow(Assigner):
        async def assign(self, db, request):
            await asyncio.sleep(5)
            return "variant"

    base, variant = Named("base"), Named("variant")
    runtime = _runtime(Slow())
    async with runtime.lifespan(lambda: Database.open(tmp_path / "c.redb"), {"base": base, "variant": variant}):
        await _run(runtime, "c1")
    assert base.served == ["c1"]


async def test_a_switched_off_assigner_is_not_asked(tmp_path: Path) -> None:
    assigner = Assigner()
    base, variant = Named("base"), Named("variant")
    runtime = _runtime(assigner, feature_flags={"experiments": False})
    async with runtime.lifespan(lambda: Database.open(tmp_path / "d.redb"), {"base": base, "variant": variant}):
        await _run(runtime, "c1")
    assert base.served == ["c1"] and assigner.requests == []


async def test_the_default_agent_is_offered_as_not_explicit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGUI_AGENT", raising=False)
    assigner = Assigner()
    base, variant = Named("base"), Named("variant")
    runtime = _runtime(assigner)
    async with runtime.lifespan(
        lambda: Database.open(tmp_path / "e.redb"),
        {"base": base, "pydantic_ai": Named("pydantic_ai"), "variant": variant},
    ):
        await _run(runtime, "c1", agent=None)
    assert assigner.requests[0].requested == "base"
    assert assigner.requests[0].explicit is False
    assert variant.served == ["c1"]


def test_two_contributors_refuse_the_boot_naming_both() -> None:
    a = Extension("a", policy=Policy(agent_assignment=Assigner))
    b = Extension("b", policy=Policy(agent_assignment=Assigner))
    assert resolve_agent_assignment({}) is None
    with pytest.raises(ValueError, match="a, b both contribute an agent assignment"):
        resolve_agent_assignment({"a": a, "b": b})
