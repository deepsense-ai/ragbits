"""Skills-owned configuration.

One knob: where the deployment's skills live, for a server that was not handed a directory in code.
Read here rather than in the extension body so the ``.env`` handling and the ``.env.example``
placeholder rule are the same ones every other setting gets (:mod:`rb2.config`).
"""

from __future__ import annotations

import os
from pathlib import Path

from rb2.adapters.pydantic import build_context, build_tools


def skills_dir() -> Path | None:
    """The directory ``RAGBITS_SKILLS_DIR`` names, or ``None`` when a deployment declared none.

    ``None`` is the installed-but-unconfigured state: the extension loads no skills and contributes
    no tool and no prompt text. An explicit path handed to :func:`rb2.skills.skills` wins over
    this — the app that ships its own skills next to its code should not also have to set an
    environment variable to be believed.
    """
    load_env()
    value = configured(os.getenv("RAGBITS_SKILLS_DIR"))
    return Path(value) if value else None
