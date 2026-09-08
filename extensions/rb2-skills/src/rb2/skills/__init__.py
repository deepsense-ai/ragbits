"""SKILL.md-style skills for a served agent — a serve extension (ADR 0075).

A skill is a directory holding one ``SKILL.md``: a ``description`` the model chooses on, and a body
it reads only after choosing. The app points the extension at the directory its skills live in::

    from pathlib import Path
    from rb2.skills import skills

    app.use(skills(Path(__file__).parent / "skills"))

or a deployment sets ``RAGBITS_SKILLS_DIR`` and the installed extension finds them by itself.
Installed with neither, it loads nothing and hands the model nothing — no tool, no prompt text.

Every skill is parsed **when the extension is constructed**, and anything malformed fails the
server start naming every problem at once (:meth:`SkillsExtension._configure`). The cost is that
editing a skill needs a restart; the alternative — re-reading the directory per turn — would put a
filesystem walk on every turn of every conversation and let a turn believe something no boot check
ever saw.

The extension declares exactly one part, ``capability`` (ADR 0038): no schema, no routes, no
surface, and nothing published to the unauthenticated ``/api/config``. Uninstalling it removes the
tool and the prompt text and leaves nothing behind.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rb2.core.extension import Extension

from .capability import BLOCK_KIND, SkillMenu, SkillsCapability
from .config import skills_dir
from .loader import MAX_BODY_BYTES, MAX_DESCRIPTION_CHARS, Skill, SkillError, SkillSet, load_skills

logger = logging.getLogger("serve")

#: The extension's durable identifier (ADR 0020), spelled once: it is the entry-point name, the
#: ``Extension.id``, and the qualifier core builds ``skills__read_skill`` out of.
EXTENSION_ID = "skills"

# What an app author or a block consumer reaches for. The tool class, the renderer, the parser and
# the env accessor stay importable from their own modules, but are not promised here: a public
# surface is a promise, and nothing outside this package needs those four to keep one.
__all__ = [
    "BLOCK_KIND",
    "EXTENSION_ID",
    "MAX_BODY_BYTES",
    "MAX_DESCRIPTION_CHARS",
    "Skill",
    "SkillError",
    "SkillMenu",
    "SkillSet",
    "SkillsCapability",
    "SkillsExtension",
    "extension",
    "load_skills",
    "skills",
]


@dataclass
class SkillsExtension(Extension):
    """The skills extension, carrying the set it loaded.

    The set is reachable rather than buried in the capability provider because two callers need it:
    :meth:`_configure`, which turns its errors into a boot failure, and anything introspecting a
    built app (a test, an operator asking what this server actually loaded).
    """

    skill_set: SkillSet = field(default_factory=SkillSet)

    def _configure(self, app: Any) -> None:
        """Boot-time validation, run by ``RagbitsApp.fastapi()`` before a single request is served.

        A malformed skill fails the start, listing **every** problem at once — one restart shows the
        whole list, the same discipline a broken connection tool class gets. A directory that was
        configured and holds nothing is a warning, not an error: the app asked for skills and has
        none, which is worth saying out loud but is not a reason to refuse to serve.
        """
        if self.skill_set.errors:
            raise ValueError("invalid skills:\n  - " + "\n  - ".join(self.skill_set.errors))
        if self.skill_set:
            logger.info(
                "[skills] loaded %d skill(s) from %s: %s",
                len(self.skill_set.skills),
                self.skill_set.root,
                ", ".join(self.skill_set.names),
            )
        elif self.skill_set.root is not None:
            logger.warning("[skills] no skills found in %s — the agent is offered none", self.skill_set.root)


def skills(directory: str | Path | None = None) -> SkillsExtension:
    """The app's declaration: ``app.use(skills(Path(__file__).parent / "skills"))``.

    ``directory`` omitted falls back to ``RAGBITS_SKILLS_DIR``, so the same call serves an app that
    ships its skills and a deployment that mounts them. Loading happens here, eagerly, so the
    errors exist by the time ``configure`` runs.
    """
    root = Path(directory) if directory is not None else skills_dir()
    loaded = load_skills(root)
    # Logged here as well as raised in `configure`, because the two run on different paths: core
    # calls `configure` only for an app built through `RagbitsApp.fastapi()` (ADR 0020), so a bare
    # `build_fastapi_app` — `rb2.serve.run()`, the plain module server — would otherwise drop a
    # malformed skill in silence. There the log line is the only signal there is.
    for error in loaded.errors:
        logger.error("[skills] %s", error)
    ext = SkillsExtension(id=EXTENSION_ID, skill_set=loaded)
    ext.capability = SkillsCapability(loaded, qualifier=EXTENSION_ID)
    ext.configure = ext._configure
    return ext


def extension() -> SkillsExtension:
    """The zero-config entry point: whatever ``RAGBITS_SKILLS_DIR`` names, or nothing at all.

    ``app.use(skills(...))`` overrides this by id, which is how an app that ships its own skills
    beats the environment.
    """
    return skills()
