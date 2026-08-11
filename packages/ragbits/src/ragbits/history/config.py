"""Configuration: env loading, tenant + model defaults.

Everything the PoC can be pointed at a different model with is centralised here, so the rest of
the code carries no environment knowledge. (Database location lives in ``history.db`` —
``RAGBITS_DB_PATH``/``RAGBITS_STATE_DIR``.)
"""

from __future__ import annotations

import os

from dotenv import load_dotenv

_ENV_LOADED = False


def load_env() -> None:
    """Load the repo-root ``.env`` once so API keys etc. are visible via ``os.getenv``.

    With no explicit path, ``load_dotenv`` searches upward from this file's directory, so this
    keeps working regardless of how deep the package lives inside the workspace.
    Existing environment variables win (``override=False``): shell-exported API keys are not clobbered.
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_dotenv(override=False)
    _ENV_LOADED = True


# tenant_id is carried in every row because the target system is multi-tenant.
# Real isolation / PII / retention / forking are out of scope for this PoC.
def default_tenant() -> str:
    load_env()
    return os.getenv("RAGBITS_TENANT_ID", "demo-tenant")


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
