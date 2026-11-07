"""``PiAgentAdapter`` against the real ``pi`` CLI and a real model — opt-in.

Runs only with ``RAGBITS_PI_LIVE=1``, and skips unless ``pi`` is on ``PATH`` and a provider is logged
in (``pi auth check``). ``RAGBITS_PI_LIVE_PROVIDER`` / ``RAGBITS_PI_LIVE_MODEL`` pick the provider and
model; without them the first ready provider of ``anthropic`` and ``openai-codex`` runs on Pi's
default model for it. These spend real tokens (on a subscription login, real quota)::

    RAGBITS_PI_LIVE=1 RAGBITS_PI_LIVE_PROVIDER=openai-codex uv run pytest tests/test_adapter_pi_live.py -v
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess

import pytest
from ag_ui.core import EventType, RunAgentInput, UserMessage
from rb2.adapters.pi import PiAgentAdapter
from rb2.core.adapter import TurnContext
from rb2.core.capability import Capability
from rb2.core.tool_declaration import declare_tool

pytestmark = pytest.mark.skipif(os.environ.get("RAGBITS_PI_LIVE") != "1", reason="set RAGBITS_PI_LIVE=1 to run")


def _ready(provider: str) -> bool:
    try:
        result = subprocess.run(
            ["pi", "auth", "check", "--provider", provider, "--json"], capture_output=True, text=True, timeout=60
        )
        return json.loads(result.stdout or "{}").get("status") == "ready"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


@pytest.fixture(scope="module")
def provider() -> str:
    if shutil.which("pi") is None:
        pytest.skip("the pi CLI is not installed")
    wanted = os.environ.get("RAGBITS_PI_LIVE_PROVIDER")
    for candidate in [wanted] if wanted else ["anthropic", "openai-codex"]:
        if _ready(candidate):
            return candidate
    pytest.skip(f"no Pi provider is logged in ({wanted or 'anthropic, openai-codex'}); run `pi` and /login")


async def _secret_word(city: str) -> str:
    """Look up the secret word for a city.

    Args:
        city: City name.
    """
    return f"The secret word for {city} is PELICAN."


SECRET = declare_tool(_secret_word, name="vault__secret_word").bind(_secret_word)


def _ctx(text: str, memory: bytes | None = None) -> TurnContext:
    run_input = RunAgentInput(
        thread_id="live", run_id="r", messages=[UserMessage(id="u", role="user", content=text)],
        tools=[], context=[], state=None, forwarded_props={},
    )  # fmt: skip
    return TurnContext(
        tenant_id="live", conversation_id="live", run_input=run_input, memory=memory,
        capabilities=Capability(tools=[SECRET]),
    )  # fmt: skip


def _adapter(provider: str) -> PiAgentAdapter:
    return PiAgentAdapter(
        provider=provider,
        model=os.environ.get("RAGBITS_PI_LIVE_MODEL"),
        thinking="low",
        system_prompt="You are a terse assistant. Use your tools when asked.",
    )


async def test_tool_call_streaming_and_resume(provider):
    adapter = _adapter(provider)
    first = _ctx("Use your tool to look up the secret word for Oslo, then tell me the word.")
    events = [event async for event in adapter.stream(first)]

    starts = [e for e in events if e.type == EventType.TOOL_CALL_START]
    assert [e.tool_call_name for e in starts] == ["vault__secret_word"]
    result = next(e for e in events if e.type == EventType.TOOL_CALL_RESULT)
    assert "PELICAN" in result.content
    reply = "".join(e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT)
    assert "PELICAN" in reply.upper()
    assert len([e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT]) > 1  # token-level
    assert first.usage["output_tokens"] > 0 and first.model

    second = _ctx("Which city did I ask about? Answer with one word.", memory=first.memory_outcome.full)
    events = [event async for event in adapter.stream(second)]
    reply = "".join(e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT)
    assert "oslo" in reply.lower()


async def test_cancel_stops_pi_and_keeps_the_user_message(provider):
    adapter = _adapter(provider)
    ctx = _ctx("Write a 500-word story about a lighthouse keeper.")
    started = asyncio.Event()

    async def consume():
        async for event in adapter.stream(ctx):
            if event.type == EventType.TEXT_MESSAGE_CONTENT:
                started.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=120)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    kept = json.loads(ctx.memory_outcome.entries[0])
    assert kept[-1]["message"]["role"] == "user"
