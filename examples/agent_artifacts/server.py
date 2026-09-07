"""Serve the report agent from ``agent.py``, demonstrating artifacts in and out of the agent.

This is the "bring your own agent" flow (like ``examples/openai_travel``), plus the two artifact
directions:

1. ``rb2.create_app()`` builds the app and its UI config; ``app.set_uploads(True)`` turns on the
   composer's file picker (``supports_upload`` in ``GET /api/config``).
2. ``PydanticAgentAdapter(agent=report_agent)`` serves the ``Agent`` from ``agent.py``. Uploaded
   files ride the trailing user message as native AG-UI multimodal content and Pydantic AI's own
   AG-UI machinery hands them to the model; the ``write_report`` tool calls
   ``rb2.emit_artifact`` to produce a file, which the adapter persists to the tenant blob store
   and streams as a ``ragbits.artifact`` event before ``RUN_FINISHED``.
3. ``app.fastapi(adapters=...)`` serves that adapter keyed by its ``sdk`` string (``pydantic_ai``);
   ``uvicorn.run(...)`` exposes it on the API the ragbits frontend speaks (default :8100).

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/agent_artifacts/server.py

then start the frontend (``cd channels/web && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=anthropic:...`` + ``ANTHROPIC_API_KEY``).

Or just run ``mise r examples:agent-artifacts`` to start both at once.
"""

from __future__ import annotations

import rb2
import uvicorn

# Runnable as a script: examples/agent_artifacts/ is sys.path[0], so the sibling agent imports as-is.
from agent import report_agent
from rb2.core.config import serve_host, serve_port
from rb2.adapters.pydantic import PydanticAgentAdapter

app = rb2.create_app()

adapters = {"pydantic_ai": PydanticAgentAdapter(agent=report_agent)}


app.set_welcome(
    title="Upload a file, get a report",
    message="Attach a document (or just describe what you need) and I'll write it up as a "
    "downloadable markdown report.",
)
app.set_conversation_starters(
    [
        "Draft a one-page project brief for a mobile expense tracker",
        "Summarize the attached document into a report",
        "Turn these notes into a structured meeting summary",
    ]
)
app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")
app.set_uploads(True)  # show the composer's file picker; uploads ride the trailing user message


if __name__ == "__main__":
    uvicorn.run(app.fastapi(adapters=adapters), host=serve_host(), port=serve_port())
