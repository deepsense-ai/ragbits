"""Desktop sign-in — the smallest project the ragbits desktop app signs in to with a username and password.

The launcher (`ragbits up`) owns browser sign-in: its email-and-password accounts are the way in
(ADR 0195). ``auth(authorization_server=True)`` makes the project an OAuth authorization server
(ADR 0267), which is what the desktop app's **Sign in…** button talks to: the app opens the
consent page in the browser, the person signs in with their password and allows the app, and the
browser hands the code back to the app on a loopback port.

Run it with ``./serve.sh`` (see README.md).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import rb2
from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.auth import auth
from rb2.config import load_env
from rb2.desktop import desktop

load_env()

# A function-shaped agent is a path ragbits cannot credential-screen, and is refused by default. This
# agent has no tools, so there is nothing to screen; say so explicitly (a real deployment with tools
# uses Ragbits ToolSpecs instead).
os.environ.setdefault("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")

# `test` answers offline, so the example runs without a model key.
MODEL = os.environ.get("PYDANTIC_AI_MODEL") or ("openai:gpt-4o-mini" if os.environ.get("OPENAI_API_KEY") else "test")

agent = Agent(
    MODEL,
    instructions="You live in the corner of the person's screen. Answer in one to three short sentences.",
    defer_model_check=True,
)


app = rb2.create_app()
app.configure([auth(authorization_server=True)])
app.add_channel(desktop(title="Desktop sign-in", hotkey="Ctrl+Shift+Space", agent="desk"))


@app.agent(name="desk")
async def desk(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
