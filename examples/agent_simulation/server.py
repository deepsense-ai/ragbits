"""A test-only project exposing the Simulations console, with an offline default target."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import rb2
from rb2 import WebChannel
from rb2.simulations import simulations

sys.path.insert(0, str(Path(__file__).parent))
from targets import registrations  # noqa: E402


def build() -> rb2.RagbitsApp:
    app = rb2.create_app().add_channel(WebChannel().set_welcome(title="Agent simulation lab"))
    # Runs, transcripts and metrics are kept in the server's own database (the default store).
    app.configure(
        [
            simulations(
                *registrations(os.getenv("SIMULATION_MODEL")),
                max_concurrent=2,
                max_queued=2,
                callback_timeout=30,
                run_timeout=120,
            )
        ]
    )
    return app


if __name__ == "__main__":
    # Ragbits honors the launcher's AGUI_UDS/PORT settings; no separate production chat target exists.
    build().run()
