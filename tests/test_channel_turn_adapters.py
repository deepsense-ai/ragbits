"""Trusted channel adapters use the ordinary turn contract without public registration."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from ag_ui.core import BaseEvent, RunAgentInput, RunErrorEvent, RunFinishedEvent, RunStartedEvent, UserMessage
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext
from rb2.core.context import current_context
from rb2.core.extension import Extension, Turn
from rb2.core.hooks import TurnHooks
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.db import Database


class Action:
    sdk = "channel_action"

    def __init__(self, *, fails=False, wait=None):
        self.fails = fails
        self.wait = wait
        self.calls = 0

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        assert current_context().user_id == ctx.principal.user_id
        self.calls += 1
        ctx.memory_outcome = NoMemory(NoMemoryReason.WITHHELD)
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        if self.wait is not None:
            self.wait.set()
            await asyncio.Event().wait()
        if self.fails:
            raise ValueError("action failed")
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


class Hooks(TurnHooks):
    def __init__(self):
        self.before = []
        self.after = []
        self.errors = []
        self.commits = []

    async def before_turn(self, ctx, db):
        self.before.append(ctx.channel_id)

    async def after_commit(self, ctx, turn_index, emit):
        self.after.append(ctx.channel_id)

    def on_turn_error(self, ctx, exc):
        self.errors.append(ctx.channel_id)

    def in_commit(self, ctx, txn, turn_index):
        self.commits.append(ctx.channel_id)


def request():
    return RunAgentInput(
        thread_id="thread",
        run_id="run",
        messages=[UserMessage(id="user", content="own words")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": "channel_action"},
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_private_action_runs_hooks_once_without_entering_registry(tmp_path: Path, fails: bool):
    hooks = Hooks()
    runtime = AgentRuntime(extensions={"probe": Extension(id="probe", turn=Turn(hooks=hooks))})
    action = Action(fails=fails)
    async with runtime.lifespan(lambda: Database.open(tmp_path / "channel.redb")):
        handle = await runtime.run_turn(Principal("owner", "tenant"), request(), channel="scheduled", adapter=action)
        events = [event async for event in handle]
        assert runtime.adapters == {}
        assert hooks.before == hooks.commits == ["scheduled"]
        assert hooks.after == ([] if fails else ["scheduled"])
        assert hooks.errors == (["scheduled"] if fails else [])
        assert any(isinstance(event, RunErrorEvent) for event in events) is fails
        denied = Action()
        handle = await runtime.run_turn(Principal("other", "tenant"), request(), channel="slack", adapter=denied)
        assert [event.code async for event in handle] == ["not_found"]
        assert denied.calls == 0


async def test_cancelling_channel_action_records_one_cancelled_turn(tmp_path: Path):
    hooks = Hooks()
    runtime = AgentRuntime(extensions={"probe": Extension(id="probe", turn=Turn(hooks=hooks))})
    started = asyncio.Event()
    async with runtime.lifespan(lambda: Database.open(tmp_path / "cancel.redb")):
        handle = await runtime.run_turn(
            Principal("owner", "tenant"), request(), channel="slack", adapter=Action(wait=started)
        )
        await started.wait()
        handle.cancel()
        _ = [event async for event in handle]
        assert hooks.before == hooks.commits == ["slack"]
        assert hooks.after == []
