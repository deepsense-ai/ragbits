"""Skills for a served agent — a serve extension (ADR 0075, ADR 0118).

A skill is a **bundle**: a directory holding one ``SKILL.md`` — YAML frontmatter in the Claude
Code format, then the procedure as markdown — and whatever sits beside it. Two namespaces hold
them:

- **shipped** — the deployment's own, on disk next to the app, loaded and validated at boot::

      from pathlib import Path
      from rb2.skills import skills

      app.use(skills(Path(__file__).parent / "skills"))

  or a deployment sets ``RAGBITS_SKILLS_DIR``.
- **personal** — a user's own, imported through ``/api/skills/import`` (a zip or a directory's
  files), stored per ``(tenant, user)`` with its bytes in the app's file storage, private to
  the user who imported it.

Each skill says who may invoke it (``user-invocable`` / ``disable-model-invocation``): the model
reaches its menu through ``skills__read_skill``, the user through ``/name args`` in the composer.
The runtime is **tools only** this phase (decision 6): a bundle's hooks, shell commands and
scripts are kept and reported, never run.

The extension declares: a schema (``skills/personal_skills``), the ``/api/skills`` router, the
per-turn ``capability`` (ADR 0038), its two tools for the launcher console (``console_tools``,
ADR 0241), a web surface, a static feature config, and ``configure``, which fails the boot on a
malformed shipped skill naming every problem at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from rb2.db import Database
from rb2.ext import WEB_CHANNEL_ID, Console, Data, Erasure, Extension, Server, ServerContext, Turn, WebSurface
from rb2.ext.files import DatabaseFileStorage, FileStorage, LocalDirectoryFileStorage

from .bundle import (
    FORMAT_VERSION,
    KNOWN_FIELDS,
    MAX_BODY_BYTES,
    MAX_BUNDLE_BYTES,
    MAX_BUNDLE_FILES,
    MAX_LISTING_CHARS,
    InvocationMode,
    SkillBundle,
    SkillError,
    SkillManifest,
    UnavailableBehaviour,
    invocation_mode,
    parse_bundle,
    read_zip,
    write_zip,
)
from .capability import BLOCK_KIND, INVOKED_BLOCK_KIND, InvokedSkill, SkillMenu, SkillsCapability
from .catalog import ResolvedSkill, SkillCatalog
from .config import PICKER_PLACEMENTS, skills_dir, skills_files_dir, skills_picker
from .loader import MAX_DESCRIPTION_CHARS, Skill, SkillSet, load_skills, skill_scope
from .service import MAX_PERSONAL_SKILLS, LimitReached, SkillService
from .store import EXTENSION_ID, SCHEMA, SkillRecord, SkillStore, on_tenant_erase

logger = logging.getLogger("serve")

__all__ = [
    "BLOCK_KIND",
    "EXTENSION_ID",
    "FORMAT_VERSION",
    "INVOKED_BLOCK_KIND",
    "KNOWN_FIELDS",
    "MAX_BODY_BYTES",
    "MAX_BUNDLE_BYTES",
    "MAX_BUNDLE_FILES",
    "MAX_DESCRIPTION_CHARS",
    "MAX_LISTING_CHARS",
    "MAX_PERSONAL_SKILLS",
    "PICKER_PLACEMENTS",
    "InvocationMode",
    "InvokedSkill",
    "LimitReached",
    "PickerPlacement",
    "ResolvedSkill",
    "Skill",
    "SkillBundle",
    "SkillCatalog",
    "SkillError",
    "SkillManifest",
    "SkillMenu",
    "SkillRecord",
    "SkillService",
    "SkillSet",
    "SkillStore",
    "SkillsCapability",
    "Skills",
    "SkillsExtension",
    "UnavailableBehaviour",
    "extension",
    "invocation_mode",
    "load_skills",
    "parse_bundle",
    "read_zip",
    "skill_scope",
    "skills",
    "write_zip",
]

FilesFactory = Callable[[Database], FileStorage]

#: Where the chat shows the skills picker — see :data:`PICKER_PLACEMENTS`.
PickerPlacement = Literal["above", "composer", "off"]


def _default_files(db: Database) -> FileStorage:
    """The file storage personal bundles use: a directory when ``RAGBITS_SKILLS_FILES_DIR`` names
    one, else the database's own ``core/files`` table."""
    directory = skills_files_dir()
    return LocalDirectoryFileStorage(directory) if directory is not None else DatabaseFileStorage(db)


class Skills:
    """The shipped skill set and the file-storage seam — an :class:`~rb2.ext.ExtensionSource`
    (ADR 0257) and the skills extension's state (ADR 0256).

    The set is reachable rather than buried in the capability provider because two callers need
    it: :meth:`_configure`, which turns its errors into a boot failure, and the router, which
    lists it beside the caller's personal skills. Reading a part (``.capability``, ``.configure``)
    falls through to the extension this object produces.
    """

    def __init__(
        self,
        skill_set: SkillSet,
        files_for: FilesFactory,
        commands: frozenset[str],
        picker: PickerPlacement = "above",
    ) -> None:
        self.skill_set = skill_set
        self.files_for = files_for
        self.commands = commands
        self.picker = picker
        self._extension: Extension | None = None

    def as_extension(self) -> Extension:
        """The extension this skill set produces — built once."""
        if self._extension is None:
            from .router import router

            capability = SkillsCapability(
                self.skill_set, qualifier=EXTENSION_ID, files_for=self.files_for, commands=self.commands
            )

            @asynccontextmanager
            async def lifespan(ctx: ServerContext) -> AsyncIterator[Skills]:
                store = SkillStore(ctx.db, self.files_for(ctx.db))
                store.recover()

                async def cleanup():
                    while True:
                        await store.collect()
                        await asyncio.sleep(30)

                worker = asyncio.create_task(cleanup())
                try:
                    yield self
                finally:
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker

            self._extension = Extension(
                EXTENSION_ID,
                data=Data(schema=SCHEMA, erasure=Erasure(tenant=on_tenant_erase)),
                turn=Turn(capability=capability),
                server=Server(
                    routers=[router], lifespan=lifespan, config=self._feature_config, configure=self._configure
                ),
                console=Console(tools=capability.console_catalog()),
                surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
            )
        return self._extension

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.as_extension(), name)

    def scopes(self) -> list[tuple[str, str]]:
        """Every scope a restricted shipped skill gates on, as ``(id, description)`` pairs.

        Handed to the scope catalog by the app, the way a connection catalog's is::

            rb2.permissions.register(app, scopes=[*conns.scopes(), *procedures.scopes()])

        The skill's own description is the description, because it is already written to say when
        the procedure applies — which is exactly what an operator deciding whether to grant it
        needs to read. Only restricted skills appear: a scope that gates nothing is a tick an
        operator would read as conferring access it does not confer.
        """
        return [(skill_scope(skill.name), skill.description) for skill in self.skill_set.restricted]

    def service_for(self, db: Database) -> SkillService:
        """The one validation-and-update service (decision 4), over this app's database and files."""
        return SkillService(db, self.files_for(db), commands=self.commands)

    def _configure(self, app: Any) -> None:
        """Boot-time validation, run by ``RagbitsApp.fastapi()`` before a single request is served.

        A malformed shipped skill fails the start, listing **every** problem at once. A directory
        that was configured and holds nothing is a warning, not an error.
        """
        errors = [
            *self.skill_set.errors,
            *(f"{name}: a built-in command has this name" for name in self.skill_set.names if name in self.commands),
        ]
        if errors:
            raise ValueError("invalid skills:\n  - " + "\n  - ".join(errors))
        if self.skill_set:
            restricted = [skill.name for skill in self.skill_set.restricted]
            logger.info(
                "[skills] loaded %d shipped skill(s) from %s: %s%s",
                len(self.skill_set.skills),
                self.skill_set.root,
                ", ".join(self.skill_set.names),
                f" (restricted: {', '.join(restricted)})" if restricted else "",
            )
            for skill in self.skill_set.skills:
                for item in skill.bundle.unavailable:
                    if item.executes:
                        logger.warning("[skills] %s: %s", skill.name, item.detail)
        elif self.skill_set.root is not None:
            logger.warning("[skills] no skills found in %s — the agent is offered none", self.skill_set.root)

    def _feature_config(self) -> dict:
        """Static and public (``/api/config`` is unauthenticated): that personal skills exist, the
        format, the limits, where the picker goes. Never a skill name — the list is behind
        ``/api/skills``."""
        return _feature_config(self.picker)


def _feature_config(picker: PickerPlacement = "above") -> dict:
    return {
        "personal": True,
        "format": FORMAT_VERSION,
        "picker": picker,
        "limits": {
            "max_personal_skills": MAX_PERSONAL_SKILLS,
            "max_bundle_bytes": MAX_BUNDLE_BYTES,
            "max_bundle_files": MAX_BUNDLE_FILES,
        },
    }


def skills(
    directory: str | Path | None = None,
    *,
    files: FileStorage | FilesFactory | None = None,
    commands: Iterable[str] = (),
    picker: PickerPlacement | None = None,
) -> Skills:
    """The app's configuration: ``app.configure([skills(Path(__file__).parent / "skills")])``.

    ``directory`` omitted falls back to ``RAGBITS_SKILLS_DIR``; ``files`` is the storage personal
    bundles' bytes go to — a :class:`FileStorage`, a ``db -> FileStorage`` factory, or ``None``
    for the default (``RAGBITS_SKILLS_FILES_DIR``, else the database). ``commands`` are the slash
    commands the application's server runs itself (``/compact``): no skill may take one's name,
    and a skill that already has one is never invoked by it. ``picker`` is where the chat shows
    the skills picker: ``"above"`` the composer (the default), ``"composer"`` — inside the
    composer's bar, next to the text box — or ``"off"``, leaving the composer's ``/`` menu as the
    only way in; omitted, ``RAGBITS_SKILLS_PICKER`` decides.
    """
    placement = picker if picker is not None else (skills_picker() or "above")
    if placement not in PICKER_PLACEMENTS:
        raise ValueError(f"skills picker must be one of {', '.join(PICKER_PLACEMENTS)}; got {placement!r}")
    root = Path(directory) if directory is not None else skills_dir()
    loaded = load_skills(root)
    # Logged as well as raised in `configure`: core calls `configure` only for an app built through
    # `RagbitsApp.fastapi()`, so a bare `build_fastapi_app` would otherwise drop a malformed skill in silence.
    for error in loaded.errors:
        logger.error("[skills] %s", error)
    if files is None:
        files_for: FilesFactory = _default_files
    elif callable(files) and not isinstance(files, FileStorage):
        files_for = files  # type: ignore[assignment]
    else:
        storage = files

        def files_for(db: Database) -> FileStorage:
            return storage  # type: ignore[return-value]

    return Skills(loaded, files_for, frozenset(commands), placement)  # type: ignore[arg-type]


def extension() -> Skills:
    """The zero-config entry point: whatever the environment names, personal skills always."""
    return skills()


#: The name the skill set had while it subclassed ``Extension`` (before ADR 0257).
SkillsExtension = Skills
