"""Serve the research desk ``agent.py`` builds on the web channel.

Run it behind the launcher (``mise run dev research_desk``) for the console's Sub-agents page, or
bare (``uv run examples/research_desk/server.py``, with the chat UI built once via
``cd channels/web && npm run build --workspace=apps/chat``) and chat at http://127.0.0.1:8100.
"""

from __future__ import annotations

import os
from pathlib import Path

from agent import app
from rb2.web import WebChannel

CHAT_DIST = Path(__file__).resolve().parents[2] / "channels" / "web" / "apps" / "chat" / "dist"

app.add_channel(
    WebChannel()
    .set_title("Research desk")
    .set_welcome(
        title="What should we look into?",
        message=(
            "Ask a question that needs facts. Researchers fan out on it, a reviewer checks the draft, and "
            "the tray above the composer opens each one to show what it did."
        ),
    )
    .set_conversation_starters(
        [
            "Is a heat pump worth it for a 1970s house in Poland?",
            "What changed in EU AI Act obligations for chatbots this year?",
            "Compare the real cost of owning an EV and a hybrid over five years",
        ]
    )
    .set_frontend(CHAT_DIST if (CHAT_DIST / "index.html").is_file() else os.environ.get("RAGBITS_FRONTEND_DIST"))
)


if __name__ == "__main__":
    app.run()
