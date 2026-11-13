"""The agent itself — plain Pydantic AI, no serving concerns. Rendered by `ragbits init --framework
pydantic_ai` and then given its own instructions; nothing else here changed."""

from __future__ import annotations

from config import config
from pydantic_ai import Agent

INSTRUCTIONS = """\
You are the Acme Helpdesk assistant for a fictional company, Acme. Answer questions about
using Acme's products clearly and briefly, and say so when you do not know.
"""

agent = Agent(
    # The model is configuration, not code: config.model ("<provider>:<model>"), or
    # PYDANTIC_AI_MODEL in .env to override it on one machine.
    config.model,
    instructions=INSTRUCTIONS,
    # Resolve the provider (and its API key) on the first turn, not at import: the server and its
    # chat UI come up before a key is in .env, and the first answer names what is missing.
    defer_model_check=True,
)


@agent.instructions
def house_style() -> str:
    """config.house_style, read on every turn: an edit in the console reaches the next answer."""
    return config.house_style
