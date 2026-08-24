"""The demo adapter registry: what the server serves when nothing was registered.

The adapter *seam* is ``rb2.core.adapter``; this is the HTTP layer's default fill for it.
It lives in ``rb2.serve`` rather than core because it names the adapter distributions by
hand (``rb2-adapters-pydantic``, ``rb2-adapters-claude``, ``rb2-adapters-openai``),
which the framework-free layer is forbidden from importing (@nb/adr/0040) — core resolves
adapters only through the ``rb2.adapters`` entry-point group. Every import here is lazy
and guarded, so a deployment serves the adapters it has installed.
"""

from __future__ import annotations

import logging

from rb2.core.adapter import AgentAdapter

logger = logging.getLogger("serve")


def build_adapters() -> dict[str, AgentAdapter]:
    """The demo adapter registry: one entry per adapter distribution that is installed.

    The concrete adapters live in optional distributions (``rb2-adapters-pydantic``,
    ``rb2-adapters-claude``, ``rb2-adapters-openai``); ``ragbits`` depends on none of
    them, so a deployment installs only the ones it serves. Each entry is therefore built behind a
    ``try/except ImportError`` — a minimal install (say, pydantic + claude only) serves the adapters
    it has instead of failing at boot; a skipped adapter is logged so a *missing* distribution is
    not silent. Imports are local so merely importing ``rb2.serve.adapters`` does not require any
    distribution.
    """
    from rb2.history.config import claude_agent_model, openai_agents_model, pydantic_ai_model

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


def default_adapters() -> dict[str, AgentAdapter]:
    """What ``create_app()`` serves when not given adapters: ``init_agent`` registrations when
    there are any, the demo pair otherwise."""
    from rb2.core.registration import build_registered_adapters, registered_agents

    if registered_agents():
        return build_registered_adapters()
    return build_adapters()


__all__ = ["build_adapters", "default_adapters"]
