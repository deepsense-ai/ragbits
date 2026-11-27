"""The reference image's agent server — the smallest project that conforms.

Real projects put an agent behind this surface (an adapter package plus a model key); the
reference image ships the stock surface alone, because what `ragbits-conform` judges is the
image contract — health, frontend, launcher-only routes — not the agent behind it.
"""

from __future__ import annotations

import os

import rb2
from rb2.web import WebChannel

# The contract's frontend duty (contract/agent-image/v1.md): the image builds its bundle and sets
# RAGBITS_FRONTEND_DIST to it, and the main file passes it on — the server reads nothing from the
# environment itself. The admin console link is the application's and defaults to the
# launcher's `/admin/`.
app = rb2.create_app().add_channel(
    WebChannel()
    .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))
    .set_welcome(
        title="Reference agent",
        message="The reference ragbits agent image. Copy this project, add your agent.",
    )
)

if __name__ == "__main__":
    app.run()
