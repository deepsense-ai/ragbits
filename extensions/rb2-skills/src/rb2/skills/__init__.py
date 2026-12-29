"""Skills for a served agent — a serve extension.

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
per-turn ``capability``, its two tools for the launcher console (``console_tools``),
a web surface, a static feature config, and ``configure``, which fails the boot on a
malformed shipped skill naming every problem at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields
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
from .clients import SkillClient
from .company import (
    CompanySkill,
    CompanySkills,
    MirroredSkill,
    NameTaken,
    NoSuchSkill,
    NotAuthor,
    NotPublished,
    SyncResult,
)
from .config import PICKER_PLACEMENTS, skills_dir, skills_files_dir, skills_picker
from .copies import Copies, Sync, SyncState
from .loader import MAX_DESCRIPTION_CHARS, Skill, SkillSet, load_skills, skill_scope
from .service import MAX_PERSONAL_SKILLS, LimitReached, SkillService
from .store import EXTENSION_ID, SCHEMA, SkillRecord, SkillStore, on_tenant_erase
from .submissions import PublishFailed, PullRequest, SkillPublisher, Submission, Submissions, SubmissionState

logger = logging.getLogger("serve")

__all__ = [
    "BLOCK_KIND",
    "CompanySkill",
    "CompanySkills",
    "Copies",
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
    "MirroredSkill",
    "NameTaken",
    "NoSuchSkill",
    "NotAuthor",
    "NotPublished",
    "PICKER_PLACEMENTS",
    "InvocationMode",
    "InvokedSkill",
    "LimitReached",
    "PickerPlacement",
    "PublishFailed",
    "PullRequest",
    "ResolvedSkill",
    "Skill",
    "SkillBundle",
    "SkillCatalog",
    "SkillClient",
    "SkillError",
    "SkillManifest",
    "SkillMenu",
    "SkillPublisher",
    "SkillRecord",
    "SkillService",
    "SkillSet",
    "SkillStore",
    "SkillsCapability",
    "Submission",
    "SubmissionState",
    "Submissions",
    "Sync",
    "SyncState",
    "SyncResult",
    "Skills",
    "SkillsUi",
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


@dataclass(frozen=True)
class SkillsUi:
    """The words the skills panel uses for this deployment, sent in the public feature config.

    Strings only: never a skill name. ``core_owner``, ``shipped_owner`` and ``organization``
    are noun phrases the panel puts after "the" or "in"/"with" (``"Core team"``, ``"the company"``);
    a subtitle given here replaces that tab's default line.
    """

    app_name: str = "this app"
    core_owner: str = "Core team"
    shipped_owner: str = "App team"
    #: Who a published skill is shared with: "Skills shared by people in <organization>".
    organization: str = "your organization"
    review_noun: str = "review"
    marketplace_subtitle: str | None = None
    core_subtitle: str | None = None
    personal_subtitle: str | None = None
    submissions_subtitle: str | None = None
    #: A second sentence for the On/Off tooltip, after "On and Off apply to <app_name> only.".
    on_off_note: str | None = None
    # Fields added later go last, so positional calls keep their meaning.
    #: The label of the skill page's button to ``source_url`` ("GitHub").
    source_label: str = "Source"
    #: Other places a skill can be used, as rows of the skill page's "Try it out"; none by default.
    clients: tuple[SkillClient, ...] = ()
    #: The tags a skill may carry (``metadata.tags``, at most three); none hides the tag picker and filter.
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name == "clients":
                if not isinstance(value, tuple) or not all(isinstance(item, SkillClient) for item in value):
                    raise TypeError("SkillsUi.clients must be a tuple of SkillClient")
            elif field.name == "tags":
                if not isinstance(value, tuple) or not all(isinstance(item, str) and item.strip() for item in value):
                    raise TypeError("SkillsUi.tags must be a tuple of non-empty strings")
                if any("," in item for item in value):
                    raise ValueError("SkillsUi.tags must not contain commas: metadata.tags is comma-separated")
            elif not isinstance(value, str) and not (value is None and field.name.endswith(("_subtitle", "_note"))):
                raise TypeError(f"SkillsUi.{field.name} must be a string, not {type(value).__name__}")

    def as_config(self) -> dict:
        subtitles = {
            tab: text
            for tab, text in (
                ("marketplace", self.marketplace_subtitle),
                ("core", self.core_subtitle),
                ("personal", self.personal_subtitle),
                ("submissions", self.submissions_subtitle),
            )
            if text is not None
        }
        config: dict = {
            "app_name": self.app_name,
            "core_owner": self.core_owner,
            "shipped_owner": self.shipped_owner,
            "organization": self.organization,
            "review_noun": self.review_noun,
            "subtitles": subtitles,
            "source_label": self.source_label,
            "clients": [client.as_config() for client in self.clients],
            "tags": list(self.tags),
        }
        if self.on_off_note is not None:
            config["on_off_note"] = self.on_off_note
        return config


def _default_files(db: Database) -> FileStorage:
    """The file storage personal bundles use: a directory when ``RAGBITS_SKILLS_FILES_DIR`` names
    one, else the database's own ``core/files`` table."""
    directory = skills_files_dir()
    return LocalDirectoryFileStorage(directory) if directory is not None else DatabaseFileStorage(db)


class Skills:
    """The shipped skill set and the file-storage seam — an :class:`~rb2.ext.ExtensionSource`
    and the skills extension's state.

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
        publisher: SkillPublisher | None = None,
        ui: SkillsUi | None = None,
    ) -> None:
        self.skill_set = skill_set
        self.files_for = files_for
        self.commands = commands
        self.picker = picker
        self.publisher = publisher
        self.ui = ui or SkillsUi()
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

            app.configure([rb2.permissions.permissions(scopes=[*conns.scopes(), *procedures.scopes()])])

        The skill's own description is the description, because it is already written to say when
        the procedure applies — which is exactly what an operator deciding whether to grant it
        needs to read. Only restricted skills appear: a scope that gates nothing is a tick an
        operator would read as conferring access it does not confer.
        """
        return [(skill_scope(skill.name), skill.description) for skill in self.skill_set.restricted]

    def service_for(self, db: Database) -> SkillService:
        """The one validation-and-update service (decision 4), over this app's database and files."""
        return SkillService(db, self.files_for(db), commands=self.commands, tags=self.ui.tags)

    def company_for(self, db: Database) -> CompanySkills:
        """The company namespace over the same store :meth:`service_for` uses."""
        return CompanySkills(self.service_for(db))

    @property
    def publishing_enabled(self) -> bool:
        """Whether the app gave a :class:`SkillPublisher`, so people can publish their skills."""
        return self.publisher is not None

    def submissions_for(self, db: Database) -> Submissions:
        """Publishing and its status, over the same store; :class:`SkillError` without a publisher."""
        if self.publisher is None:
            raise SkillError("publishing is not configured")
        service = self.service_for(db)
        return Submissions(service, CompanySkills(service), self.publisher)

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
        format, the limits, where the picker goes, the panel's words. Never a skill name — the list
        is behind ``/api/skills``."""
        return _feature_config(self.picker, publishing=self.publishing_enabled, ui=self.ui)


def _feature_config(picker: PickerPlacement = "above", *, publishing: bool = False, ui: SkillsUi | None = None) -> dict:
    return {
        "personal": True,
        "publishing": publishing,
        "format": FORMAT_VERSION,
        "picker": picker,
        "limits": {
            "max_personal_skills": MAX_PERSONAL_SKILLS,
            "max_bundle_bytes": MAX_BUNDLE_BYTES,
            "max_bundle_files": MAX_BUNDLE_FILES,
        },
        "ui": (ui or SkillsUi()).as_config(),
    }


def skills(
    directory: str | Path | None = None,
    *,
    files: FileStorage | FilesFactory | None = None,
    commands: Iterable[str] = (),
    picker: PickerPlacement | None = None,
    publisher: SkillPublisher | None = None,
    ui: SkillsUi | None = None,
) -> Skills:
    """The app's configuration: ``app.configure([skills(Path(__file__).parent / "skills")])``.

    ``directory`` omitted falls back to ``RAGBITS_SKILLS_DIR``; ``files`` is the storage personal
    bundles' bytes go to — a :class:`FileStorage`, a ``db -> FileStorage`` factory, or ``None``
    for the default (``RAGBITS_SKILLS_FILES_DIR``, else the database). ``commands`` are the slash
    commands the application's server runs itself (``/compact``): no skill may take one's name,
    and a skill that already has one is never invoked by it. ``picker`` is where the chat shows
    the skills picker: ``"above"`` the composer (the default), ``"composer"`` — inside the
    composer's bar, next to the text box — or ``"off"``, leaving the composer's ``/`` menu as the
    only way in; omitted, ``RAGBITS_SKILLS_PICKER`` decides. ``publisher`` opens the pull requests
    that publish a person's skill to the company's repos; without one, publishing is off. ``ui``
    holds the deployment's words for the panel (app name, owners, review noun); omitted, neutral ones.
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

    return Skills(loaded, files_for, frozenset(commands), placement, publisher, ui)  # type: ignore[arg-type]


def extension() -> Skills:
    """The zero-config entry point: whatever the environment names, personal skills always."""
    return skills()
