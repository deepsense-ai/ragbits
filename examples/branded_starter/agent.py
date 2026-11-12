"""The agent itself — plain Pydantic AI, no serving concerns. Rendered by `ragbits init --framework
pydantic_ai` and then given its own instructions; nothing else here changed."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from pydantic_ai import Agent

load_dotenv()  # so a .env-only PYDANTIC_AI_MODEL / API key is respected

INSTRUCTIONS = """\
You are the Acme Helpdesk assistant for a fictional company, Acme. Answer questions about
using Acme's products clearly and briefly, and say so when you do not know.
"""

agent = Agent(
    # The model is configuration, not code: set PYDANTIC_AI_MODEL in .env ("<provider>:<model>").
    os.environ.get("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    instructions=INSTRUCTIONS,
    # Resolve the provider (and its API key) on the first turn, not at import: the server and its
    # chat UI come up before a key is in .env, and the first answer names what is missing.
    defer_model_check=True,
)
