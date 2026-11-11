"""Desk Buddy — a ragbits agent one hotkey away on your desktop, that you can talk to.

The same agent on two channels: the web channel's chat UI and the **desktop channel**, whose app
shows your pet in the bottom-right corner of the screen when you press the hotkey (ADR 0263). Three
features make the desktop one what it is, and each is one line below:

- ``app.add_channel(desktop(...))`` — the desktop channel's server half: what the app boots on,
  and the route its turns run through, stamped ``desktop``.
- ``voice(...)`` — speech in and out (ADR 0264), through whichever providers have a key here:
  Mistral's Voxtral, ElevenLabs, or both — Voxtral's ears with ElevenLabs' voice. With no key the
  app is text-only.
- ``rb2-pets``, installed in the workspace, is on by itself: the figure in the corner is the
  pet each person picked in the web chat. Disable it (``RAGBITS_DISABLE_EXTENSIONS=pets``) and the
  app shows a symbol instead.

Run it — the server and the desktop app together:

    mise run examples:desktop-assistant

or by hand: ``uv run examples/desktop_assistant/server.py`` (serves on :8100), then
``cargo run --manifest-path channels/rb2-desktop/app/Cargo.toml -- --server http://localhost:8100``.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=...`` and its key); for voice, ``MISTRAL_API_KEY``
and/or ``ELEVENLABS_API_KEY``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import rb2
from agent import agent
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.config import load_env
from rb2.desktop import desktop
from rb2.voice import voice
from rb2.voice_elevenlabs import elevenlabs
from rb2.voice_mistral import mistral
from rb2.web import WebChannel

load_env()

app = rb2.create_app()

app.add_channel(
    WebChannel()
    .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))
    .set_title("Desk Buddy")
    .set_welcome(
        title="Desk Buddy",
        message="I also live on your desktop: run the desktop app and press Ctrl+Shift+Space anywhere.",
    )
    .set_conversation_starters(["What time is it?", "Give me a two-minute stretch break."])
)

# The desktop channel. Every argument is a suggestion the app boots on; a person's own
# config.toml wins (a different hotkey, say).
app.add_channel(desktop(title="Desk Buddy", hotkey="Ctrl+Shift+Space", agent="desk-buddy", speak_replies=True))


def voice_providers() -> tuple[Any, Any]:
    """``(transcriber, synthesizer)`` from whichever vendors have a key: one vendor does both
    directions; with both, Voxtral transcribes and ElevenLabs speaks. ``(None, None)`` with neither."""
    ears = mistral() if os.environ.get("MISTRAL_API_KEY") else None
    mouth = elevenlabs() if os.environ.get("ELEVENLABS_API_KEY") else None
    return ears or mouth, mouth or ears


transcriber, synthesizer = voice_providers()
if transcriber is not None:
    app.configure([voice(transcriber=transcriber, synthesizer=synthesizer)])


@app.agent(name="desk-buddy")
async def desk_buddy(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    """One turn, as a native Pydantic AI event stream. ``user_context.channel_id`` is ``desktop``
    for a turn from the app and ``web`` for one from the chat UI — the same conversation memory
    either way."""
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
