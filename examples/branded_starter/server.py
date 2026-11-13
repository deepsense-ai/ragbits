"""Acme Helpdesk — a scaffolded ragbits agent, branded through configuration alone.

Rendered by `ragbits init --framework pydantic_ai`, then configured: a title, a logo, Acme's own
theme (worn by the chat and the admin console alike), and welcome copy and conversation starters
in config.py. The chat UI is the shared host app the launcher builds — no frontend code lives in
this directory.

Optional integrations — sign-in hooks, permissions, connections — are not here: each is a
distribution you install and configure in this file, and the app runs without any of them. The
README names where each one plugs in.

Run it behind the launcher (`mise run dev branded_starter`) or bare (`uv run server.py`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import rb2
from agent import agent
from config import config
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.ext import Extension
from rb2.ext.theme import Palette, Theme
from rb2.web import WebChannel

import extensions

HERE = Path(__file__).resolve().parent

app = rb2.create_app()
app.set_app_config(config)
app.configure(rb2.load_extensions(extensions))

# The logo is a file this app serves itself. `set_logo` takes a URL relative to the agent's root,
# so the same string works at `/`, behind the launcher's `/branded-starter/` prefix, and from an
# embedded widget on another origin.
app.mount_static("/brand", HERE / "brand")

# Acme's look, written here rather than installed: a theme extension (ADR 0272). The palettes name
# roles, not CSS; ragbits renders them as the chat's stylesheet and as the admin console's tokens, and
# every role left out keeps the `ragbits` look's value.
app.add_theme(
    Extension(
        "acme",
        theme=Theme(
            label="Acme",
            light=Palette(accent="#e4002b", page="#fffaf9", sunken="#f7eeef", ink="#1d1416", line="#efdfe1"),
            dark=Palette(accent="#ff5a6e", accent_contrast="#160d0f", page="#160d0f", surface="#211417", ink="#fbeff1"),
            radius="8px",
        ),
    )
)

app.add_channel(
    WebChannel()
    .set_frontend(config.server.frontend_dist)
    .set_title("Acme Helpdesk")
    .set_logo("brand/logo.svg")
    # Acme's theme in both halves, then the stock look — the switcher cycles these, and a fresh
    # browser starts dark. Being the default, `acme-dark` is also what the admin console wears.
    .set_themes(["acme-dark", "acme", "acme-system", "deepsense"], default="acme-dark")
    .set_welcome(title=config.welcome.title, message=config.welcome.message)
    .set_conversation_starters(config.welcome.conversation_starters)
)


@app.agent(name="branded-starter")
async def branded_starter(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    """One turn, as a native Pydantic AI event stream — the adapter does the AG-UI translation."""
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
