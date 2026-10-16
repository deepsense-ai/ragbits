"""Run the **unmodified ragbits v1 application** from ``chat.py`` on the ragbits (v2) server.

This is the whole integration. ``chat.py`` is a v1 ``ChatInterface`` — the class a v1 deployment
points ``ragbits api run chat:KnowledgeDesk`` at — and it does not know this file exists.
``serve_chat_interface`` mounts it: its ``chat()`` response stream is translated to AG-UI, its
``ui_customization`` becomes the ragbits app's welcome screen, and its ``ChatContext.state``
round-trips through the ``ragbits_chat`` extension instead of the v1 client.

Contrast with the *agent*-level path (``@app.agent(framework="ragbits")``, the other adapter the
distribution declares): there a v1 agent is reused but the server entrypoint is rewritten as a ragbits
agent function. Here nothing is rewritten at all.

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/ragbits_knowledge_desk/server.py

then start the frontend (``cd channels/web && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (LiteLLM routes ``gpt-4o-mini`` by default; override with ``RAGBITS_MODEL``).

Or just run ``mise r examples:ragbits-knowledge-desk`` to start both at once.

Set ``RAGBITS_SECRET_KEY`` in production: v1 signs its state updates with it, and an ephemeral key
is regenerated on every restart.
"""

from __future__ import annotations

import rb2

# Runnable as a script: examples/ragbits_knowledge_desk/ is sys.path[0], so `chat` imports as a sibling.
from chat import KnowledgeDesk
from rb2.adapters.ragbits import serve_chat_interface
from rb2.web import WebChannel

# The web channel first (ADR 0168): no channel is on by default, and `serve_chat_interface` writes
# the interface's welcome and starters onto the web channel it finds — so it must already be there.
app = rb2.create_app().add_channel(WebChannel().set_themes(["default", "ragbits", "ragbits-dark"], default="ragbits"))

# One line. The welcome title, message and starter questions all come from the v1
# ui_customization — nothing about the app's presentation is restated here.
serve_chat_interface(app, KnowledgeDesk, name="knowledge_desk")


if __name__ == "__main__":
    app.run()
