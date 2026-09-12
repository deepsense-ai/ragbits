"""Skills-owned configuration.

Two knobs, both for a server that was not handed them in code: where the deployment's shipped
skills live, and — optionally — a directory to keep personal bundles' bytes in instead of the
database. Read here rather than in the extension body so the ``.env`` handling and the
``.env.example`` placeholder rule are the same ones every other setting gets (:mod:`rb2.config`).
"""

from __future__ import annotations

import os
from pathlib import Path

from rb2.adapters.pydantic import build_context, build_tools


def skills_dir() -> Path | None:
    """The directory ``RAGBITS_SKILLS_DIR`` names, or ``None`` when a deployment declared none.

    ``None`` is the installed-but-unconfigured state for the shipped namespace: no shipped
    skills, though personal ones still work. An explicit path handed to
    :func:`rb2.skills.skills` wins over this.
    """
    load_env()
    value = configured(os.getenv("RAGBITS_SKILLS_DIR"))
    return Path(value) if value else None


def skills_files_dir() -> Path | None:
    """The directory ``RAGBITS_SKILLS_FILES_DIR`` names for personal bundles' bytes
    (:class:`rb2.core.files.LocalDirectoryFileStorage`), or ``None`` for the database-backed
    default."""
    load_env()
    value = configured(os.getenv("RAGBITS_SKILLS_FILES_DIR"))
    return Path(value) if value else None
