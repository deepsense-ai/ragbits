"""One invocation of one skill, rendered as the text the model reads.

Whether the model asked (``skills__read_skill``) or the user did (``/name args`` in the composer),
the text is the same: a header that says which skill and which namespace, the list of everything
the bundle asks for that this deployment will not do (decision 6) — first, so it is read before
the instructions that assume it — the bundle's files and how to open one, then the body with the
arguments substituted and the shell syntax made inert (:mod:`.substitution`).
"""

from __future__ import annotations

import re

from .catalog import ResolvedSkill
from .substitution import render_body

#: ``/name args`` — the slash pick, as the composer sends it. A namespace-qualified spelling
#: (``/personal/name``) is allowed; anything else after the slash is not an invocation.
SLASH_RE = re.compile(r"\A/(?P<name>[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)?)(?:[ \t]+(?P<args>.*))?\Z", re.DOTALL)


def parse_slash(text: str | None) -> tuple[str, str] | None:
    """``(name, arguments)`` when ``text`` is a slash invocation, else ``None``."""
    if not text:
        return None
    match = SLASH_RE.match(text.strip())
    if match is None:
        return None
    return match.group("name"), (match.group("args") or "").strip()


def _size(size: int) -> str:
    return f"{size} B" if size < 1024 else f"{size / 1024:.1f} KB"


def render_invocation(
    skill: ResolvedSkill,
    arguments: str = "",
    *,
    session_id: str | None,
    file_tool: str,
) -> str:
    """The text one invocation hands the model."""
    # Saved questions are literal requests, not skill-format templates. Dollar
    # placeholders, backslashes and shell-looking examples belong to the query.
    if skill.manifest.metadata.get("source") == "hostapp-saved-question":
        body = skill.body
    else:
        body = render_body(
            skill.body,
            arguments,
            named=skill.manifest.arguments,
            session_id=session_id,
            skill_dir=skill.skill_dir,
        ).text
    lines = [f"# Skill `{skill.name}` ({skill.namespace})"]
    if skill.unavailable:
        lines.append("")
        lines.append(
            "This deployment runs skills with the agent's existing tools only. The following parts of this "
            "skill are NOT available here — do not attempt them, and tell the user if the task depends on them:"
        )
        lines.extend(f"- {item.detail}" for item in skill.unavailable)
    if skill.files:
        lines.append("")
        listed = ", ".join(f"`{entry.path}` ({entry.content_type}, {_size(entry.size)})" for entry in skill.files)
        lines.append(
            f"Bundle files — read one by calling the tool whose name ends in `{file_tool}` with this skill's name "
            f"and the path: {listed}"
        )
    lines.append("")
    lines.append(body)
    return "\n".join(lines)


def render_user_invocation(skill: ResolvedSkill, arguments: str, *, session_id: str | None, file_tool: str) -> str:
    """The turn block for a slash invocation: the user chose the skill, so the model follows it now."""
    shown = f" with arguments `{arguments}`" if arguments else ""
    return (
        f"The user invoked the skill `/{skill.name}`{shown}. Follow the instructions below for this turn; "
        "they are the user's request.\n\n"
        + render_invocation(skill, arguments, session_id=session_id, file_tool=file_tool)
    )


__all__ = ["SLASH_RE", "parse_slash", "render_invocation", "render_user_invocation"]
