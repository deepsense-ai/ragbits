"""Rendering a skill body for one invocation: argument substitution, and shell syntax made inert.

The rules are the documented ones (:data:`~rb2.skills.bundle.FORMAT_VERSION`), restated where
applied. One pass over the original text; an argument's value is inserted literally and never
re-scanned, so ``$1`` inside an argument stays ``$1``. The ``${CLAUDE_*}`` variables go in after
the arguments, as the format orders it.

The one place this module departs from the format on purpose is the shell syntax. Claude Code
runs `` !`command` `` before the body reaches the model; this runtime has no shell (decision 6),
so :func:`neutralise_shell` replaces each placeholder with a bracketed note saying the command was
not run. The note stays inside the rendered body, next to where the output would have been,
because that is where the model will look for it — a header far above is easy to forget by the
time the model reaches ``Diff: [not run]``.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass

from .bundle import FENCED_SHELL_RE, INLINE_SHELL_RE

#: What a substitution pass may touch, matched in one alternation so that an escape (``\$1``) and
#: a placeholder are decided by the same scan. Named arguments are added per skill.
_ARGS_ALL = r"\$ARGUMENTS(?![\[\w])"
_ARGS_INDEXED = r"\$ARGUMENTS\[(?P<indexed>\d+)\]"
_ARGS_SHORT = r"\$(?P<short>\d+)"

#: Placeholder for the shell output that was never produced.
NOT_RUN = "[shell command not run in this deployment: `{command}`]"


def split_arguments(text: str) -> list[str]:
    """The invocation's arguments, quoted words kept whole (``/skill "hello world" second``).

    A stray quote falls back to whitespace splitting rather than failing the invocation: the
    text is the user's, and ``$ARGUMENTS`` still carries it whole either way.
    """
    text = text.strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return text.split()


@dataclass(frozen=True)
class Substituted:
    """A rendered body and what the pass did, for the tool result and the tests to say."""

    text: str
    consumed_arguments: bool
    shell_commands: tuple[str, ...]


def substitute_arguments(body: str, arguments: str, *, named: Sequence[str] = ()) -> tuple[str, bool]:
    """``(text, consumed)`` — the body with the argument placeholders filled, and whether any was.

    Rules applied, in the format's words: ``$ARGUMENTS`` is the whole string; ``$ARGUMENTS[N]``
    and ``$N`` are 0-based and stay literal when no such argument exists; a declared ``$name``
    maps to its position and expands to nothing when absent; a backslash before a placeholder
    escapes it and is consumed, ``\\\\$1`` keeps both backslashes and expands. A value is inserted
    as-is and never re-expanded.
    """
    words = split_arguments(arguments)
    whole = arguments.strip()
    names = [name for name in named if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name)]
    alternatives = [_ARGS_INDEXED, _ARGS_ALL, _ARGS_SHORT]
    if names:
        # Longest first, so ``$issue-number`` is not read as ``$issue`` followed by ``-number``.
        joined = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
        alternatives.append(rf"\$(?P<named>{joined})(?![\w-])")
    pattern = re.compile(r"(?P<escape>\\\\?)?(?:" + "|".join(alternatives) + ")")
    consumed = False

    def replace(match: re.Match[str]) -> str:
        nonlocal consumed
        escape = match.group("escape") or ""
        token = match.group(0)[len(escape) :]
        if escape == "\\":
            return token  # `\$1` -> literal `$1`, the backslash consumed
        prefix = escape  # `` or `\\` (both backslashes kept, then expanded)
        groups = match.groupdict()
        if groups.get("indexed") is not None or groups.get("short") is not None:
            index = int(groups.get("indexed") or groups["short"])
            if index >= len(words):
                return prefix + token  # no such argument: the placeholder stays literal
            consumed = True
            return prefix + words[index]
        if groups.get("named") is not None:
            index = names.index(groups["named"])
            consumed = consumed or index < len(words)
            return prefix + (words[index] if index < len(words) else "")
        consumed = consumed or bool(whole)
        return prefix + whole

    return pattern.sub(replace, body), consumed


def substitute_variables(body: str, *, session_id: str | None, skill_dir: str) -> str:
    """The ``${CLAUDE_*}`` variables this runtime can answer. The plugin ones and the project
    directory have no meaning here and are left exactly as written."""
    out = body.replace("${CLAUDE_SKILL_DIR}", skill_dir)
    if session_id is not None:
        out = out.replace("${CLAUDE_SESSION_ID}", session_id)
    return out


def neutralise_shell(body: str) -> tuple[str, tuple[str, ...]]:
    """Every `` !`command` `` and ```` ```! ```` block replaced by :data:`NOT_RUN`, and the commands found."""
    commands: list[str] = []

    def inline(match: re.Match[str]) -> str:
        command = match.group("command").strip()
        commands.append(command)
        return NOT_RUN.format(command=command)

    def fenced(match: re.Match[str]) -> str:
        command = " ".join(match.group("command").split())
        commands.append(command)
        return NOT_RUN.format(command=command)

    out = FENCED_SHELL_RE.sub(fenced, body)
    out = INLINE_SHELL_RE.sub(inline, out)
    return out, tuple(commands)


def render_body(
    body: str,
    arguments: str = "",
    *,
    named: Sequence[str] = (),
    session_id: str | None = None,
    skill_dir: str,
) -> Substituted:
    """The body as one invocation reads it: arguments in, variables in, shell made inert, and the
    format's ``ARGUMENTS:`` trailer when arguments were given but nothing took them."""
    text, consumed = substitute_arguments(body, arguments, named=named)
    text = substitute_variables(text, session_id=session_id, skill_dir=skill_dir)
    text, commands = neutralise_shell(text)
    if arguments.strip() and not consumed:
        text = f"{text}\n\nARGUMENTS: {arguments.strip()}"
    return Substituted(text=text, consumed_arguments=consumed, shell_commands=commands)


__all__ = [
    "NOT_RUN",
    "Substituted",
    "neutralise_shell",
    "render_body",
    "split_arguments",
    "substitute_arguments",
    "substitute_variables",
]
