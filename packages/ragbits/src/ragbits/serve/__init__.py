"""Unified AG-UI serving layer.

One FastAPI app that exposes agents written with *either* Pydantic AI or the Claude Agent SDK behind
the same API (AG-UI over SSE) and the same ragbits frontend. Per conversation it keeps two records:

- the **AG-UI event log** (``agui_events``) — what the user saw, replayable through the frontend's
  AG-UI mapper;
- the **agent-native memory** — what the agent reasons over, stored opaquely (snapshot-shaped
  SDKs: per-turn deltas journaled into ``memory_journal``; Claude Agent SDK: its session
  transcript mirrored to Postgres).

Applications build an app, register agents on it, configure the UI, and serve:

    import rb2

    app = rb2.create_app()

    @app.agent(name="my_agent")
    async def my_agent(user_input, agui_history, agent_history, user_context, settings):
        ...yield framework-native events...

    app.set_welcome(title="Hi!", message="Ask me anything.")
    app.set_conversation_starters(["What can you do?"])
    app.set_themes(["deepsense", "deepsense-dark", "default"])

    app.run()

(The older process-global ``@rb2.init_agent`` + ``rb2.run()`` flow still works.)

See ``packages/ragbits/README.md`` for the design decisions.
"""

from __future__ import annotations

from .application import RagbitsApp, UIConfig, create_app
from .artifacts import Artifact, emit_artifact
from .context import current_context
from .epilogue import Epilogue, EpilogueProducer, annotations_card
from .events import SubagentProgress, SubagentRow, text_message
from .registration import (
    AgentRegistration,
    UserContext,
    init_agent,
    registered_agents,
)


def run(host: str | None = None, port: int | None = None, uds: str | None = None) -> None:
    """Serve every globally registered agent (or the demo pair) with uvicorn. Binds a unix
    socket instead of host/port when ``uds`` is passed or ``AGUI_UDS`` is set."""
    import uvicorn

    from .app import build_fastapi_app
    from .config import serve_bind_kwargs

    uvicorn.run(build_fastapi_app(), **serve_bind_kwargs(host, port, uds))


__all__ = [
    "AgentRegistration",
    "Artifact",
    "Epilogue",
    "EpilogueProducer",
    "RagbitsApp",
    "SubagentProgress",
    "SubagentRow",
    "UIConfig",
    "UserContext",
    "annotations_card",
    "create_app",
    "current_context",
    "emit_artifact",
    "init_agent",
    "registered_agents",
    "run",
    "text_message",
]
