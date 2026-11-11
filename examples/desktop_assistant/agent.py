"""The agent itself — plain Pydantic AI, no serving concerns. Its replies are short and plain
because they are read in a small card in the corner of the screen, and often aloud."""

from __future__ import annotations

import os
from datetime import datetime

from dotenv import load_dotenv
from pydantic_ai import Agent

load_dotenv()  # so a .env-only PYDANTIC_AI_MODEL / API key is respected

INSTRUCTIONS = """\
You are a desktop assistant that lives in the corner of the person's screen. They call you up
with a hotkey in the middle of other work, often by voice, so answer in one to three short
sentences of plain text — no Markdown, no lists, no code blocks unless they ask for code.
"""

agent = Agent(
    # The model is configuration, not code: set PYDANTIC_AI_MODEL in .env ("<provider>:<model>").
    os.environ.get("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    instructions=INSTRUCTIONS,
    # Resolve the provider (and its API key) on the first turn, not at import, so the server comes
    # up before a key is set and the first answer names what is missing.
    defer_model_check=True,
)


@agent.tool_plain
def current_time() -> str:
    """The current local date and time, for questions like "what time is it" or "what day is it"."""
    return datetime.now().astimezone().strftime("%A %d %B %Y, %H:%M %Z")
