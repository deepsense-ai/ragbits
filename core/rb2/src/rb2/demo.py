"""Explicit demo composition, separate from application-owned agent registration.

Pass this registry to
``build_fastapi_app(adapters=build_adapters())`` for the SDK demo. Production applications
register their own agents on ``RagbitsApp``. Importing this module never imports an SDK.
"""

from __future__ import annotations

import logging
import os

from rb2.config import load_env
from rb2.core.adapter import AgentAdapter

logger = logging.getLogger("serve")


# --- Model defaults per SDK (env-overridable). Kept cheap; the demo may swap these. -----------------
def openai_agents_model() -> str:
    load_env()
    return os.getenv("OPENAI_AGENTS_MODEL", "gpt-4o-mini")


def claude_agent_model() -> str:
    load_env()
    # Claude Agent SDK accepts full model ids or short aliases (e.g. "haiku"); overridable via env.
    return os.getenv("CLAUDE_AGENT_MODEL", "claude-haiku-4-5")


def pydantic_ai_model() -> str:
    load_env()
    # Pydantic AI routes by "<provider>:<model>" prefix.
    return os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")


def build_adapters() -> dict[str, AgentAdapter]:
    """The demo adapter registry: one entry per adapter distribution that is installed.

    The concrete adapters live in optional distributions (``rb2-adapters-pydantic``,
    ``rb2-adapters-claude``, ``rb2-adapters-openai``); ``ragbits`` depends on none of
    them, so a deployment installs only the ones it serves. Each entry is therefore built behind a
    ``try/except ImportError`` — a minimal install (say, pydantic + claude only) serves the adapters
    it has instead of failing at boot; a skipped adapter is logged so a *missing* distribution is
    not silent. Imports are local so merely importing ``rb2.demo`` does not require any
    distribution.
    """
    adapters: dict[str, AgentAdapter] = {}

    try:
        from rb2.adapters.pydantic import build_pydantic_adapter

        adapters["pydantic_ai"] = build_pydantic_adapter(model=pydantic_ai_model())
    except ImportError as exc:
        logger.info("skipping 'pydantic_ai' adapter: %s", exc)

    try:
        from rb2.adapters.claude import ClaudeAgentAdapter

        adapters["claude_agent"] = ClaudeAgentAdapter(model=claude_agent_model())
    except ImportError as exc:
        logger.info("skipping 'claude_agent' adapter: %s", exc)

    try:
        from rb2.adapters.openai import build_openai_adapter

        adapters["openai_agents"] = build_openai_adapter(model=openai_agents_model())
    except ImportError as exc:
        logger.info("skipping 'openai_agents' adapter: %s", exc)

    return adapters
