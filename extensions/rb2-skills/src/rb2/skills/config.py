"""Skills-owned configuration.

Three knobs, all for a server that was not handed them in code: where the deployment's shipped
skills live, optionally a directory to keep personal bundles' bytes in instead of the database,
and where the chat shows the skills picker. Read here rather than in the extension body so the ``.env`` handling and the
``.env.example`` placeholder rule are the same ones every other setting gets (:mod:`rb2.config`).
"""

from __future__ import annotations

import os
from pathlib import Path

from rb2.ext.config import configured, load_env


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


#: Where the chat shows the skills picker: above the composer, inside its bar beside the text box,
#: or not at all (the composer's `/` menu still offers every user-invocable skill).
PICKER_PLACEMENTS = ("above", "composer", "off")


def skills_picker() -> str | None:
    """The placement ``RAGBITS_SKILLS_PICKER`` names (one of :data:`PICKER_PLACEMENTS`), or ``None``
    for the default. An explicit ``picker=`` handed to :func:`rb2.skills.skills` wins over this."""
    load_env()
    value = configured(os.getenv("RAGBITS_SKILLS_PICKER"))
    return value.strip().lower() if value else None
