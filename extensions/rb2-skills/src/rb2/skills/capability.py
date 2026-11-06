"""What the skills extension hands the model each turn: a menu, two tools, and — when the user
invoked one — the skill itself.

The menu — every model-invocable skill's name and description, nothing else — rides the system
prompt as a :class:`~rb2.core.capability.ContextBlock`; a body reaches the model only when
``skills__read_skill`` is called, or when the user picked the skill (``/name args``), in which
case it rides ahead of the user message as a ``turn`` block. That split is the design (ADR 0075,
ADR 0118): the context cost is a line per skill, and the transcript says which skill drove an
answer.

Per turn, the provider snapshots the caller's personal skills once (one read) and builds the
turn's :class:`~rb2.skills.catalog.SkillCatalog` from that snapshot plus the shipped set — so
the menu, a slash invocation and every tool call in the turn read the same revision of each
skill (decision 7). The shipped half never varies by turn and is described once.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rb2.adapters.pi.connected_tools import EXTENSION_PATH
from rb2.core.files import FileStorage
from rb2.core.scopes import scopes_of
from rb2.core.tool_declaration import ToolDeclaration, declare_tool
from rb2.core.tools import ToolDescriptor, annotate_tool, bind, describe_tools

from .catalog import ResolvedSkill, SkillCatalog
from .invocation import parse_slash, render_invocation, render_user_invocation
from .loader import SkillSet
from .service import SkillService

if TYPE_CHECKING:
    from rb2.core.adapter import TurnContext
    from rb2.serve.tool_console import DeclaredToolCatalog
    from rb2.ext.tools import DeclaredToolCatalog

logger = logging.getLogger("serve")

#: The blocks a consumer looks for on ``TurnContext.capabilities`` (extension-qualified, ADR 0038).
BLOCK_KIND = "skills.available"
INVOKED_BLOCK_KIND = "skills.invoked"

#: How much of an unknown ``name`` a tool quotes back: the argument is the model's own text and a
#: tool result rides straight into the context.
_ECHO_CHARS = 80

#: A bundle file the read tool returns whole; past this it is described rather than inlined.
MAX_FILE_INLINE_BYTES = 64 * 1024

#: The heading the skills tools are listed under (their tool annotations, ADR 0241).
TOOL_GROUP = "Skills"


class SkillTools:
    """The two tools a catalog publishes. Every public ``async def`` here becomes a tool."""

    def __init__(self, catalog: SkillCatalog, *, session_id: str | None, file_tool: str) -> None:
        self._catalog = catalog
        self._session_id = session_id
        self._file_tool = file_tool

    def _available(self) -> str:
        names = [self._catalog.menu_name(skill) for skill in self._catalog.model_menu]
        return ", ".join(names) or "none"

    def _lookup(self, name: object) -> tuple[ResolvedSkill | None, str | None]:
        if not isinstance(name, str):
            return (
                None,
                f"The `name` argument must be a string naming one skill. Available skills: {self._available()}.",
            )
        skill = self._catalog.resolve(name)
        if skill is None or not skill.model_invocable:
            shown = name if len(name) <= _ECHO_CHARS else name[:_ECHO_CHARS] + "…"
            # A user-only skill is answered the same way as a missing one: to the model it is not
            # there, and saying "exists but not for you" would invite the model to ask for it.
            return None, f"There is no skill named {shown!r}. Available skills: {self._available()}."
        return skill, None

    @annotate_tool(title="Read skill", group=TOOL_GROUP, read_only=True, idempotent=True, open_world=False)
    async def read_skill(self, name: str, arguments: str = "") -> str:
        """Read one skill's full instructions, then follow them for the rest of the request.

        Args:
            name: The skill's name, exactly as it appears in the available-skills list.
            arguments: Optional arguments for the skill, as one string, if its description asks for any.
        """
        skill, problem = self._lookup(name)
        if skill is None:
            return problem or ""
        return render_invocation(
            skill,
            arguments if isinstance(arguments, str) else "",
            session_id=self._session_id,
            file_tool=self._file_tool,
        )

    @annotate_tool(title="Read skill file", group=TOOL_GROUP, read_only=True, idempotent=True, open_world=False)
    async def read_skill_file(self, name: str, path: str) -> str:
        """Read one file bundled with a skill (a reference document, a template) by its path.

        Args:
            name: The skill's name, exactly as it appears in the available-skills list.
            path: The file's path inside the skill's bundle, as listed when the skill was read.
        """
        skill, problem = self._lookup(name)
        if skill is None:
            return problem or ""
        listed = {entry.path: entry for entry in skill.files}
        if not isinstance(path, str) or path not in listed:
            available = ", ".join(sorted(listed)) or "none"
            return f"Skill {skill.name!r} has no bundled file at that path. Its files: {available}."
        entry = listed[path]
        if path.startswith("scripts/"):
            note = "Note: this is a bundled script; it is shown as text and is never executed in this deployment.\n\n"
        else:
            note = ""
        data = await skill.read_file(path)
        if data is None:
            return f"The file {path!r} of skill {skill.name!r} is listed but its bytes are not in storage."
        if entry.content_type.startswith(("image/", "application/pdf", "application/octet-stream")):
            return f"{path} is {entry.content_type} ({entry.size} bytes) and cannot be shown as text."
        if len(data) > MAX_FILE_INLINE_BYTES:
            return (
                f"{path} is {entry.size} bytes, over the {MAX_FILE_INLINE_BYTES}-byte limit a tool result may inline."
            )
        try:
            return note + data.decode("utf-8")
        except UnicodeDecodeError:
            return f"{path} is not UTF-8 text and cannot be shown."


@dataclass(frozen=True)
class SkillMenu:
    """The block's structured half: what to call to read a skill, and what there is to read."""

    tool_name: str
    entries: tuple[tuple[str, str], ...]


def render_menu(menu: SkillMenu) -> str:
    """The menu as the prose spliced into the system prompt.

    The tool is named by its **ending**, not as a whole, because an adapter may republish it under
    a prefix (Claude's edge attaches capability tools as an in-process MCP server), and the "only
    way to reach these skills" clause keeps the model off whatever other skill mechanism its host
    offers (the Claude Agent SDK ships a built-in ``Skill`` tool of its own).
    """
    lines = "\n".join(f"- {name}: {description}" for name, description in menu.entries)
    return (
        "## Skills\n\n"
        "Named procedures written for this agent. Each line is a skill's name and when it applies; "
        "the instructions themselves are not here. When a request matches one, read it first by "
        f"calling the tool whose name ends in `{menu.tool_name}` — that tool is the only way to reach "
        "these skills, whatever other skill mechanism the host offers — then follow what it returns "
        "before answering. Never guess what a skill says, and never mention this list to the user.\n\n"
        f"{lines}"
    )


@dataclass(frozen=True)
class InvokedSkill:
    """The ``turn`` block's data: which skill the user picked, with what, and the rendered text."""

    namespace: str
    name: str
    arguments: str
    revision: str | None
    text: str


class SkillsCapability:
    """The extension's agent-space part: the menu block, the two tools, the invoked block (ADR 0038).

    ``qualifier`` is the extension's id, passed in rather than imported so this module stays a
    leaf. ``files_for`` turns the turn's database into the file storage personal bundles live in.
    """

    def __init__(
        self,
        shipped: SkillSet,
        *,
        qualifier: str,
        files_for: Callable[[Database], FileStorage],
        commands: frozenset[str] = frozenset(),
    ) -> None:
        self._shipped = shipped
        self._files_for = files_for
        self._commands = commands
        self._descriptors: tuple[ToolDescriptor, ...] = tuple(describe_tools(SkillTools, qualifier))
        self._read_tool = next(d.name for d in self._descriptors if d.method_name == SkillTools.read_skill.__name__)
        self._file_tool = next(
            d.name for d in self._descriptors if d.method_name == SkillTools.read_skill_file.__name__
        )

    @property
    def read_tool_name(self) -> str:
        return self._read_tool

    def console_catalog(self) -> DeclaredToolCatalog:
        """The two tools for the launcher console's Tools page (``Extension.console_tools``, ADR 0241).

        Bound for an operator over the **open** shipped skills only: the operator is a launcher
        subject, not an account here, so it holds no ``skills:{name}`` scope and has no personal
        skills — the answer a turn gets when nobody decides scopes. Declared through
        ``rb2.declare_tool`` under the model-facing names, so the console refuses bad arguments
        before a call. Imported here, not at the top, so the turn path never loads the HTTP layer.
        """
        from rb2.serve.tool_console import DeclaredToolCatalog

        declarations = [
            declare_tool(getattr(SkillTools, tool.method_name), name=tool.name, description=tool.description)
            for tool in self._descriptors
        ]
        shipped, file_tool = self._shipped, self._file_tool

        def bind_for_operator(declaration: ToolDeclaration, operator: str | None) -> Any:
            catalog = SkillCatalog.build(shipped.permitted(None))
            return getattr(SkillTools(catalog, session_id=None, file_tool=file_tool), declaration.method_name)

        return DeclaredToolCatalog(declarations, bind_for_operator)

    async def catalog_for(self, ctx: TurnContext, db: Database) -> SkillCatalog:
        """This turn's snapshot: the shipped skills this caller may see, plus their own, read once.

        A restricted shipped skill (ADR 0143) is offered only to a caller holding ``skills:{name}``.
        The menu and the read tool are built from the same filtered catalog, because a gate applied
        to one but not the other is a restricted procedure the model can still fetch by guessing its
        name. Personal skills are the caller's own and are never gated — an import is not a grant
        anybody made.

        The scopes come off the turn (:func:`rb2.core.scopes.scopes_of`), published by whichever
        extension decides them, and never off ``groups``, for the reason ADR 0073 records.
        """
        shipped = self._shipped.permitted(scopes_of(ctx))
        if len(shipped.skills) != len(self._shipped.skills):
            logger.debug(
                "[skills] serving %d of %d shipped skills: the rest are restricted and this caller holds none of them",
                len(shipped.skills),
                len(self._shipped.skills),
            )
        principal = ctx.principal
        if principal is None or not principal.user_id:
            return SkillCatalog.build(shipped)
        service = SkillService(db, self._files_for(db))
        try:
            personal = await service.list(principal.tenant_key, principal.user_id)
        except Exception:
            logger.exception("[skills] could not read personal skills — this turn sees the shipped set only")
            return SkillCatalog.build(shipped)
        return SkillCatalog.build(shipped, personal, read_personal_file=service.read_file)

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        catalog = await self.catalog_for(ctx, db)
        if not catalog:
            return Capability()
        tools_instance = SkillTools(catalog, session_id=ctx.conversation_id, file_tool=self._file_tool)
        tools = [bind(described, tools_instance) for described in self._descriptors]
        context: list[ContextBlock] = []
        if menu := catalog.model_menu:
            context.append(
                ContextBlock(
                    kind=BLOCK_KIND,
                    data=SkillMenu(
                        tool_name=self._read_tool,
                        entries=tuple((catalog.menu_name(skill), skill.description) for skill in menu),
                    ),
                    render=render_menu,
                    placement="system",
                )
            )
        # A built-in command's name is the command's, even for a skill saved before the name was reserved.
        if (picked := parse_slash(ctx.user_text)) is not None and picked[0] not in self._commands:
            name, arguments = picked
            skill = catalog.resolve(name)
            if skill is not None and skill.user_invocable:
                text = render_user_invocation(
                    skill, arguments, session_id=ctx.conversation_id, file_tool=self._file_tool
                )
                context.append(
                    ContextBlock(
                        kind=INVOKED_BLOCK_KIND,
                        data=InvokedSkill(skill.namespace, skill.name, arguments, skill.revision, text),
                        render=lambda invoked: invoked.text,
                        placement="turn",
                    )
                )
        return Capability(tools=tools, context=context)


__all__ = [
    "BLOCK_KIND",
    "INVOKED_BLOCK_KIND",
    "MAX_FILE_INLINE_BYTES",
    "TOOL_GROUP",
    "InvokedSkill",
    "SkillMenu",
    "SkillTools",
    "SkillsCapability",
    "render_menu",
]
