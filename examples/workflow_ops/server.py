"""Serve the two example workflows to the launcher console.

    uv run examples/workflow_ops/server.py

The application composes the generic feature with its own registrations and storage adapters —
this is the whole integration::

    app.configure([workflows(*registrations(), configs=..., history=...)])

The in-memory adapters keep the example self-contained; they forget everything on restart and are
per process, so a real deployment passes adapters over its own database. The routes are
launcher-only: run this directory behind a launcher (``mise run dev workflow_ops``) and open
Workflows in the console, or ``curl`` any route and get the fail-closed 401.

``RAGBITS_DISABLE_EXTENSIONS=workflows`` (or ``app.disable("workflows")``) removes the routes; the
console then reports that workflows are unavailable on this project.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import rb2
import uvicorn
from rb2.web import WebChannel
from rb2.workflows import MemoryConfigStore, MemoryRunHistory, workflows

sys.path.insert(0, str(Path(__file__).parent))
from ops import registrations  # noqa: E402


def build() -> rb2.RagbitsApp:
    app = rb2.create_app().add_channel(WebChannel().set_welcome(title="Workflow ops"))
    app.configure([workflows(*registrations(), configs=MemoryConfigStore(), history=MemoryRunHistory())])
    return app


if __name__ == "__main__":
    uvicorn.run(build().fastapi(), host="127.0.0.1", port=int(os.getenv("PORT", "8104")))
