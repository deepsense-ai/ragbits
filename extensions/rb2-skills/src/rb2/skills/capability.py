"""What the skills extension hands the model each turn: a menu, and one tool to read from it.

The menu — every skill's name and description, nothing else — rides the system prompt as a
:class:`~rb2.core.capability.ContextBlock`; the bodies stay on disk until the model asks for one
by calling ``skills__read_skill``. That split is the whole design (ADR 0075): the context cost is a
line per skill rather than a procedure per skill, and the model reads a skill's instructions only on
the turns where it decided the skill applies.

Both parts are built once, when the extension is constructed, because neither varies by turn: the
set is loaded at boot and a skill is the same text for every caller. ``for_turn`` therefore does no
work beyond handing back what it already holds — a provider runs in series with every other one
before the first token streams, so anything it does is latency on every turn.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from rb2.adapters.pi.connected_tools import EXTENSION_PATH
from rb2.core.tools import ToolSpec, bind, describe_tools

from .loader import SkillSet

if TYPE_CHECKING:
    from rb2.core.adapter import TurnContext
    from rb2.ext.tools import DeclaredToolCatalog

#: The block a consumer looks for on ``TurnContext.capabilities`` (extension-qualified, ADR 0038).
BLOCK_KIND = "skills.available"

#: How much of an unknown ``name`` the read tool quotes back. The argument is the model's own text,
#: and a tool result rides straight into the context: reflecting it whole would let one confused
#: call put kilobytes back in front of the model on the one path that exists to be cheap.
_ECHO_CHARS = 80


class SkillTools:
    """The one tool a skill set publishes. Every public ``async def`` here becomes a tool."""

    def __init__(self, skills: SkillSet) -> None:
        self._skills = skills

    async def read_skill(self, name: str) -> str:
        """Read one skill's full instructions, then follow them for the rest of the request.

        Args:
            name: The skill's name, exactly as it appears in the available-skills list.
        """
        # The argument is the model's, so it is treated as input from outside: typed, normalised,
        # and never reflected back at length. Every branch answers rather than raises — the model
        # can recover from being told what went wrong and which names exist; a tool failure would
        # cost the turn a retry to learn less.
        available = ", ".join(self._skills.names) or "none"
        if not isinstance(name, str):
            return f"The `name` argument must be a string naming one skill. Available skills: {available}."
        # Names are lower-case by construction (the loader's name rule), so normalising loses
        # nothing and spares the round trip a stray space or capital would otherwise cost.
        skill = self._skills.get(name.strip().lower())
        if skill is None:
            shown = name if len(name) <= _ECHO_CHARS else name[:_ECHO_CHARS] + "…"
            return f"There is no skill named {shown!r}. Available skills: {available}."
        return skill.body


@dataclass(frozen=True)
class SkillMenu:
    """The block's structured half: what to call to read a skill, and what there is to read.

    ``tool_name`` is carried rather than spelled into the prose because core qualifies tool names
    (``{extension id}__{method}``); a prompt that hard-codes the qualified name is a second place for
    it to be written, and the model would eventually be told to call something that does not exist.
    """

    tool_name: str
    entries: tuple[tuple[str, str], ...]


def render_menu(menu: SkillMenu) -> str:
    """The menu as the prose spliced into the system prompt.

    The tool is named by its **ending**, not as a whole, because an adapter may republish it under a
    prefix: Claude's edge attaches capability tools as an in-process MCP server, so the model is
    offered ``mcp__capabilities__skills__read_skill``. A prompt naming the bare qualified name is
    therefore wrong on exactly one of the four SDKs, and wrong in the way that costs a turn — the
    model looks for a tool it was told about, does not find it, and reaches for whatever else its
    host calls a skill (the Claude Agent SDK ships a built-in ``Skill`` tool of its own). Both halves
    of that were watched happening before this wording, and the "only way to reach these skills"
    clause is the second half's answer.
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


class SkillsCapability:
    """The set's agent-space part: the menu block plus the read tool (ADR 0038).

    ``qualifier`` is the extension's id, passed in rather than imported so this module stays a leaf
    (the id is spelled once, next to the entry point, per ADR 0020). Core turns it into the tool's
    qualified name, which is also what the menu tells the model to call.
    """

    def __init__(self, skills: SkillSet, *, qualifier: str) -> None:
        self._skills = skills
        instance = SkillTools(skills)
        self._tools: tuple[ToolSpec, ...] = tuple(
            bind(described, instance) for described in describe_tools(SkillTools, qualifier)
        )
        read_tool = next(spec for spec in self._tools if spec.method_name == SkillTools.read_skill.__name__)
        self._block = ContextBlock(
            kind=BLOCK_KIND,
            data=SkillMenu(
                tool_name=read_tool.name,
                entries=tuple((skill.name, skill.description) for skill in skills.skills),
            ),
            render=render_menu,
            placement="system",
        )

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        """This turn's set — empty when nothing loaded, so an unconfigured install costs nothing.

        A fresh list each turn: the merge appends the caller's specs into its own list, and handing
        out the same mutable one twice is a bug waiting for the first extension that trims it.
        """
        if not self._skills:
            return Capability()
        return Capability(tools=list(self._tools), context=[self._block])
