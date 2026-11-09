"""The demo agents' fixtures an adapter ships its built-in demo with (ADR 0255) — prompts, the
weather tool and each SDK's demo model. Never part of a served application's turn."""

from __future__ import annotations

from rb2.demo import claude_agent_model, openai_agents_model, pydantic_ai_model
from rb2.history.runners._common import CLAUDE_SYSTEM_PROMPT, SYSTEM_PROMPT, get_weather

__all__ = [
    "CLAUDE_SYSTEM_PROMPT",
    "SYSTEM_PROMPT",
    "claude_agent_model",
    "get_weather",
    "openai_agents_model",
    "pydantic_ai_model",
]
