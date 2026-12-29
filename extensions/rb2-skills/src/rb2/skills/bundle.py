"""The skill bundle: the Claude Code ``SKILL.md`` format, parsed but never rewritten.

A bundle is a directory — one ``SKILL.md`` plus whatever sits beside it (``references/``,
``templates/``, ``scripts/``, a stray ``examples.md``) — handed around here as a mapping of
relative path to bytes. Parsing reads the frontmatter and the body out of ``SKILL.md`` so the
server can list, choose and render the skill; it changes nothing. The bytes that came in are the
bytes that go out on export, field for field and file for file, because a skill written for one
host must survive a round trip through this one.

The format is **pinned to the documented one** (:data:`FORMAT_VERSION`): the field table of
Claude Code's skills reference as of September 2026, whose rules are restated inline where this
module applies them. A field the table does not name is kept, not refused — the spec calls that
forward compatibility and so does this module — but it is reported as unknown so an author sees a
typo. The versioned fixtures under ``tests/fixtures/skill_bundles/`` are the executable form of
that pin: a change to the parser that alters what a fixture round-trips to is a format change and
gets a new fixture version, never a quiet edit.

What this module deliberately does **not** do is act on the execution-only parts of the format.
``hooks``, ``shell``, ``scripts/``, a ``!`command``` in the body: every one of them is kept as
data and named in :attr:`SkillBundle.unavailable`, so the listing, the UI and the tool result can
all say the same thing — "this skill asks for something this deployment does not run" — and
nothing executes (decision 6 of the migration record). :mod:`.substitution` is the part that
renders a body for a turn, and it neutralises the shell syntax rather than expanding it.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import yaml
from rb2.ext.files import FileStorageError, validate_key

#: Which documented format the parser implements. Bumped when the parser's behaviour changes
#: for an existing fixture; the fixture directory of the same name pins what that means.
FORMAT_VERSION = "claude-code-skills-2026-09"

#: The one file a bundle must hold, spelled as the format spells it. A differently-cased file
#: is not it: a case-insensitive filesystem would accept what a zip or Linux then refuses.
SKILL_FILE = "SKILL.md"

#: Every frontmatter field the documented format names, in the table's order. Anything else in
#: the frontmatter is preserved and reported as unknown.
KNOWN_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "when_to_use",
    "argument-hint",
    "arguments",
    "disable-model-invocation",
    "user-invocable",
    "allowed-tools",
    "disallowed-tools",
    "model",
    "effort",
    "context",
    "agent",
    "background",
    "hooks",
    "paths",
    "shell",
    "metadata",
    "license",
    "compatibility",
)

#: The listing cap the format applies to ``description`` + ``when_to_use`` together. Applied here
#: as a refusal rather than a truncation: a menu line is in every turn's prompt, and a skill whose
#: author cannot see it was cut is a skill that is chosen on text they never wrote.
MAX_LISTING_CHARS = 1536

#: Ceiling on one skill's body — read whole into the model's context on invocation.
MAX_BODY_BYTES = 64 * 1024

#: Ceilings on the rest of a bundle. Reference files are read on demand through a tool, so they
#: cost nothing until asked for, but a bundle is stored per user and replaced whole per revision.
MAX_BUNDLE_BYTES = 8 * 1024 * 1024
MAX_BUNDLE_FILES = 200

#: What a skill may be called. It travels as a tool argument, a slash command, a storage key and
#: a directory name, so it is the intersection: lower-case letters, digits, ``_`` and ``-``. The
#: format allows upper-case (filesystem rules); a mixed-case name is one the model cannot spell
#: reliably, so it is refused with the fix rather than lower-cased behind the author's back.
NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?\Z")

#: The format reserves ``synced`` for its own download directory.
RESERVED_NAMES = frozenset({"synced"})

#: ``---`` on the first line, the YAML, ``---`` — matched whole, so a file whose first line is
#: ``---`` but which never closes the block is an error, not a body that begins with a dash line.
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?:(?P<meta>.*?)\r?\n)?---[ \t]*(?:\r?\n(?P<body>.*))?\Z", re.DOTALL)

#: `` !`command` `` where the ``!`` opens the line or follows whitespace (the format's rule: an
#: ``!`` glued to another character is literal text), and the ```` ```! ```` fenced block form.
INLINE_SHELL_RE = re.compile(r"(?:(?<=^)|(?<=\s))!`(?P<command>[^`\n]+)`", re.MULTILINE)
FENCED_SHELL_RE = re.compile(r"^```!\s*\n(?P<command>.*?)\n```[ \t]*$", re.MULTILINE | re.DOTALL)

#: The documented spellings of a boolean field, case-insensitive.
_TRUE = frozenset({"yes", "on", "1", "true"})
_FALSE = frozenset({"no", "off", "0", "false"})

#: Where a skill works, as ``metadata.works_in`` spells it: in this app and other tools, only in
#: this app, or only outside it. Kept in ``metadata`` so the bundle stays valid everywhere else.
WORKS_IN: tuple[str, ...] = ("everywhere", "app_only", "outside_app")

#: How many tags ``metadata.tags`` may hold.
MAX_TAGS = 3

#: How a skill may be invoked, derived from two booleans of the format (:func:`invocation_mode`).
InvocationMode = Literal["both", "user", "agent", "neither"]


class SkillError(ValueError):
    """One bundle could not be accepted. Carries the reason, phrased for whoever wrote it."""


@dataclass(frozen=True)
class UnavailableBehaviour:
    """One thing a bundle asks for that this deployment does not do.

    ``kind`` is a closed vocabulary the UI keys badges on; ``detail`` is the sentence a person or
    the model reads. ``executes`` says whether the format would have *run* something here
    (a shell command, a hook, a script) — the class of behaviour decision 6 rules out — or merely
    applied a setting this runtime has no counterpart for (a model override, a permission grant).
    """

    kind: str
    detail: str
    executes: bool = False


@dataclass(frozen=True)
class SkillManifest:
    """The frontmatter, verbatim as a mapping, with typed readers for the fields the server acts on.

    ``fields`` is the YAML mapping exactly as it parsed — every documented key, every unknown
    key, every value in the type YAML gave it — and is what export writes back through
    :attr:`SkillBundle.skill_md` (which is verbatim anyway). The readers below normalise for
    *use*: a boolean spelled ``yes``, a list spelled as a string. They never write back.
    """

    fields: Mapping[str, Any] = field(default_factory=dict)

    def _string(self, key: str) -> str | None:
        value = self.fields.get(key)
        return value if isinstance(value, str) else None

    def _bool(self, key: str, default: bool) -> bool:
        value = self.fields.get(key)
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise SkillError(f"frontmatter `{key}` must be a boolean (yes/no, on/off, 1/0, true/false), got {value!r}")

    def _words(self, key: str, *, separators: str = " ,") -> tuple[str, ...]:
        """A field the format takes as "space- or comma-separated string, or YAML list"."""
        value = self.fields.get(key)
        if value is None:
            return ()
        if isinstance(value, str):
            return tuple(word for word in re.split(f"[{re.escape(separators)}]+", value.strip()) if word)
        if isinstance(value, list):
            return tuple(str(item).strip() for item in value if str(item).strip())
        raise SkillError(f"frontmatter `{key}` must be a string or a list, got {type(value).__name__}")

    @property
    def name(self) -> str | None:
        return self._string("name")

    @property
    def description(self) -> str | None:
        return self._string("description")

    @property
    def when_to_use(self) -> str | None:
        return self._string("when_to_use")

    @property
    def argument_hint(self) -> str | None:
        return self._string("argument-hint")

    @property
    def arguments(self) -> tuple[str, ...]:
        """Named positional arguments — ``$name`` in the body maps to that position."""
        return self._words("arguments", separators=" ,")

    @property
    def disable_model_invocation(self) -> bool:
        return self._bool("disable-model-invocation", False)

    @property
    def user_invocable(self) -> bool:
        return self._bool("user-invocable", True)

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        # Comma-separated only: a Bash rule such as ``Bash(git add *)`` holds spaces of its own.
        value = self.fields.get("allowed-tools")
        if isinstance(value, str) and "(" in value:
            return tuple(rule.strip() for rule in value.split(",") if rule.strip())
        return self._words("allowed-tools")

    @property
    def disallowed_tools(self) -> tuple[str, ...]:
        return self._words("disallowed-tools")

    @property
    def model(self) -> str | None:
        return self._string("model")

    @property
    def effort(self) -> str | None:
        return self._string("effort")

    @property
    def context(self) -> str | None:
        return self._string("context")

    @property
    def agent(self) -> str | None:
        return self._string("agent")

    @property
    def background(self) -> bool:
        return self._bool("background", True)

    @property
    def hooks(self) -> Mapping[str, Any]:
        value = self.fields.get("hooks")
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise SkillError(f"frontmatter `hooks` must be a mapping of event names, got {type(value).__name__}")
        return value

    @property
    def paths(self) -> tuple[str, ...]:
        return self._words("paths", separators=",")

    @property
    def shell(self) -> str:
        value = self.fields.get("shell")
        return "bash" if value is None else str(value)

    @property
    def metadata(self) -> Mapping[str, Any]:
        value = self.fields.get("metadata")
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise SkillError(f"frontmatter `metadata` must be a mapping, got {type(value).__name__}")
        return value

    @property
    def restricted(self) -> bool:
        """Whether this skill is offered only to a caller holding its scope.

        Spelled ``metadata: {restricted: true}`` rather than as a top-level key: the format's field
        table is closed (:data:`KNOWN_FIELDS`) and belongs to the format's authors, while
        ``metadata`` is the map it leaves a deployment for its own markers — the same place an
        imported question already records its ``source``. A bundle carrying it stays a valid bundle
        everywhere else, which is the property that matters for something that imports and exports.

        Anything but a boolean is refused rather than guessed at: the failure mode of guessing is a
        procedure served to everyone that was meant to be gated.
        """
        value = self.metadata.get("restricted")
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise SkillError(f"frontmatter `metadata.restricted` must be true or false, got {value!r}")

    @property
    def works_in(self) -> str | None:
        """``metadata.works_in``, one of :data:`WORKS_IN`; ``None`` when absent or not one of them."""
        value = self.metadata.get("works_in")
        return value if value in WORKS_IN else None

    @property
    def tags(self) -> tuple[str, ...]:
        """``metadata.tags``: one comma-separated string (``"Dev, Data"``); none when absent or not a string."""
        value = self.metadata.get("tags")
        if not isinstance(value, str):
            return ()
        return tuple(tag.strip() for tag in value.split(",") if tag.strip())

    @property
    def license(self) -> str | None:
        return self._string("license")

    @property
    def compatibility(self) -> str | None:
        return self._string("compatibility")

    @property
    def unknown_fields(self) -> tuple[str, ...]:
        return tuple(key for key in self.fields if key not in KNOWN_FIELDS)


def invocation_mode(manifest: SkillManifest) -> InvocationMode:
    """The format's two booleans folded into one word: who may invoke this skill.

    ``user-invocable: false`` hides it from the slash menu; ``disable-model-invocation: true``
    keeps it out of the model's menu. Both defaults are "yes", so a new skill is ``both``
    (decision 7); both set the other way is ``neither`` — kept, listed, never offered.
    """
    user, agent = manifest.user_invocable, not manifest.disable_model_invocation
    if user and agent:
        return "both"
    if user:
        return "user"
    if agent:
        return "agent"
    return "neither"


@dataclass(frozen=True)
class BundleFile:
    """One file beside ``SKILL.md``: where it sits and what it is, never its bytes (those ride
    the file storage; see ``store``)."""

    path: str
    content_type: str
    size: int


@dataclass(frozen=True)
class SkillBundle:
    """One parsed bundle: what the server acts on, and the verbatim bytes it acts on it from."""

    #: The identity — the directory name on disk, the name under which it is stored.
    name: str
    manifest: SkillManifest
    #: The line the model chooses on: ``description``, or the body's first non-empty markdown
    #: line when the format's fallback applies; ``when_to_use`` appended when present.
    description: str
    #: The markdown after the frontmatter, stripped of surrounding blank lines — what a turn renders.
    body: str
    #: ``SKILL.md`` exactly as it arrived. Export writes these bytes, not a re-serialisation.
    skill_md: bytes
    #: Every other file, relative path -> bytes, in path order.
    files: Mapping[str, bytes] = field(default_factory=dict)
    #: Everything the bundle asks for that this deployment does not do (decision 6).
    unavailable: tuple[UnavailableBehaviour, ...] = ()

    @property
    def mode(self) -> InvocationMode:
        return invocation_mode(self.manifest)

    @property
    def listing(self) -> tuple[BundleFile, ...]:
        return tuple(BundleFile(path, content_type_for(path), len(data)) for path, data in self.files.items())


# --- parsing ---------------------------------------------------------------------------------


def _yaml_reason(exc: yaml.YAMLError) -> str:
    """One line saying what PyYAML choked on, and where — a boot failure lists many of these."""
    problem = getattr(exc, "problem", None)
    mark = getattr(exc, "problem_mark", None)
    if problem and mark is not None:
        return f"line {mark.line + 1}, column {mark.column + 1}: {problem}"
    return " ".join(str(exc).split())


def split_frontmatter(text: str, *, source: str = SKILL_FILE) -> tuple[dict[str, Any], str]:
    """``(fields, body)`` for one ``SKILL.md``'s text.

    The format's rule, applied as written: the frontmatter is read only when the opening ``---``
    is the file's first line; otherwise the whole file is the body. A file that opens the block
    and never closes it is refused rather than read as a body that happens to start with a
    dash line — that is always a fence somebody forgot, and the alternative hands the model a
    procedure that begins with ``description:``.
    """
    if not text.startswith("---"):
        return {}, text
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise SkillError(
            f"{source}: the frontmatter opened with `---` on line 1 but never closed — add the closing `---` line"
        )
    try:
        meta = yaml.safe_load(match.group("meta") or "") or {}
    except yaml.YAMLError as exc:
        raise SkillError(f"{source}: frontmatter is not valid YAML ({_yaml_reason(exc)})") from exc
    if not isinstance(meta, dict):
        raise SkillError(f"{source}: frontmatter must be a mapping of keys to values, got {type(meta).__name__}")
    if any(not isinstance(key, str) for key in meta):
        raise SkillError(f"{source}: every frontmatter key must be a string")
    return meta, match.group("body") or ""


def _first_markdown_line(body: str) -> str | None:
    """The format's fallback for a missing ``description``: the first non-empty line, minus a heading
    marker, so a skill that says ``# Refunds`` is listed as ``Refunds``."""
    for line in body.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped
    return None


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise SkillError(
            f"{name!r} is not a usable skill name — lower-case letters, digits, `_` and `-`, starting and "
            "ending with a letter or digit, at most 64 characters"
        )
    if name.lower() in RESERVED_NAMES:
        raise SkillError(f"{name!r} is a name the skill format reserves")
    return name


def unavailable_behaviours(
    manifest: SkillManifest, body: str, files: Mapping[str, bytes]
) -> tuple[UnavailableBehaviour, ...]:
    """Everything this bundle asks for that the tools-only runtime does not do (decision 6).

    Listed, never acted on. The distinction ``executes`` draws — would the format have run a
    program here — is what the UI badges and what the tool result leads with.
    """
    found: list[UnavailableBehaviour] = []
    commands = [m.group("command").strip() for m in INLINE_SHELL_RE.finditer(body)]
    commands += [" ".join(m.group("command").split()) for m in FENCED_SHELL_RE.finditer(body)]
    if commands:
        shown = "; ".join(f"`{command[:80]}`" for command in commands[:5])
        more = f" (and {len(commands) - 5} more)" if len(commands) > 5 else ""
        found.append(
            UnavailableBehaviour(
                "shell-injection",
                f"{len(commands)} dynamic shell command(s) in the body are not run; their placeholders stay "
                f"unexpanded: {shown}{more}",
                executes=True,
            )
        )
    if manifest.hooks:
        events = ", ".join(sorted(str(event) for event in manifest.hooks))
        found.append(UnavailableBehaviour("hooks", f"frontmatter hooks ({events}) are not registered", executes=True))
    scripts = sorted(path for path in files if path.startswith("scripts/"))
    if scripts:
        found.append(
            UnavailableBehaviour(
                "scripts",
                f"{len(scripts)} bundled script(s) ({', '.join(scripts[:5])}{', …' if len(scripts) > 5 else ''}) are "
                "stored as files and never executed",
                executes=True,
            )
        )
    shell_tools = [rule for rule in manifest.allowed_tools if rule.split("(")[0] in {"Bash", "PowerShell"}]
    if shell_tools:
        found.append(
            UnavailableBehaviour(
                "shell-tools",
                f"`allowed-tools` grants a shell ({', '.join(shell_tools)}); this agent has no shell tool",
                executes=True,
            )
        )
    if "shell" in manifest.fields:
        found.append(
            UnavailableBehaviour("shell", f"`shell: {manifest.shell}` selects a shell tool that does not exist here")
        )
    if manifest.allowed_tools and not (len(shell_tools) == len(manifest.allowed_tools)):
        found.append(
            UnavailableBehaviour(
                "allowed-tools", "`allowed-tools` does not widen permissions; the agent's own tools apply"
            )
        )
    if manifest.disallowed_tools:
        found.append(UnavailableBehaviour("disallowed-tools", "`disallowed-tools` does not narrow the agent's tools"))
    if manifest.context is not None or manifest.agent is not None or "background" in manifest.fields:
        found.append(
            UnavailableBehaviour(
                "fork", "`context`/`agent`/`background` (a forked subagent) is not run; the skill is read in place"
            )
        )
    if manifest.model is not None:
        found.append(
            UnavailableBehaviour("model", f"`model: {manifest.model}` is not applied; the agent's model answers")
        )
    if manifest.effort is not None:
        found.append(UnavailableBehaviour("effort", f"`effort: {manifest.effort}` is not applied"))
    if manifest.paths:
        found.append(UnavailableBehaviour("paths", "`paths` does not gate activation; there are no working files here"))
    return tuple(found)


def content_type_for(path: str) -> str:
    """A media type from the extension — the storage needs one, and a bundle file has no other
    source of it. Markdown and text stay text so the read tool can show them; the rest is bytes."""
    lower = path.lower()
    for suffix, media in (
        (".md", "text/markdown"),
        (".markdown", "text/markdown"),
        (".txt", "text/plain"),
        (".json", "application/json"),
        (".yaml", "application/yaml"),
        (".yml", "application/yaml"),
        (".csv", "text/csv"),
        (".html", "text/html"),
        (".py", "text/x-python"),
        (".sh", "text/x-shellscript"),
        (".js", "text/javascript"),
        (".ts", "text/typescript"),
        (".png", "image/png"),
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".pdf", "application/pdf"),
    ):
        if lower.endswith(suffix):
            return media
    return "application/octet-stream"


#: Media types besides ``text/*`` whose bytes are text.
TEXT_TYPES = frozenset({"application/json", "application/yaml"})


def is_text_type(content_type: str) -> bool:
    """Whether a file of this media type is text: the page shows it and the editor writes it."""
    return content_type.startswith("text/") or content_type in TEXT_TYPES


def parse_bundle(name: str, files: Mapping[str, bytes], *, source: str | None = None) -> SkillBundle:
    """Parse one bundle — ``{relative path: bytes}`` with a ``SKILL.md`` — or raise :class:`SkillError`.

    ``name`` is the identity the caller already has (the directory, the upload's name) and the
    frontmatter ``name``, when present, must agree with it: the format says the field is display
    only and the directory wins, and here the two spellings would otherwise diverge the first time
    a bundle is renamed on import. ``source`` labels error messages (a path on disk, an upload).
    """
    label = source or name
    validate_name(name)
    if SKILL_FILE not in files:
        present = ", ".join(sorted(files)) or "nothing"
        raise SkillError(
            f"{label}: no {SKILL_FILE} — a skill bundle is a directory holding exactly that file (found: {present})"
        )
    if len(files) > MAX_BUNDLE_FILES:
        raise SkillError(f"{label}: {len(files)} files, over the {MAX_BUNDLE_FILES}-file limit")
    total = sum(len(data) for data in files.values())
    if total > MAX_BUNDLE_BYTES:
        raise SkillError(f"{label}: the bundle is {total} bytes, over the {MAX_BUNDLE_BYTES}-byte limit")
    others: dict[str, bytes] = {}
    for path in sorted(files):
        if path == SKILL_FILE:
            continue
        if path.lower() == SKILL_FILE.lower():
            raise SkillError(f"{label}: {path!r} would shadow {SKILL_FILE} on a case-insensitive filesystem")
        try:
            validate_key(path)
        except FileStorageError as exc:
            raise SkillError(f"{label}: bundle file {path!r} cannot be stored ({exc})") from exc
        if not isinstance(files[path], bytes | bytearray):
            raise SkillError(f"{label}: bundle file {path!r} must be bytes")
        others[path] = bytes(files[path])

    skill_md = bytes(files[SKILL_FILE])
    try:
        # ``utf-8-sig``: a byte-order mark (Windows editors) would otherwise defeat the first-line
        # ``---`` rule. The verbatim bytes keep the mark; only the parse ignores it.
        text = skill_md.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SkillError(f"{label}: {SKILL_FILE} is not UTF-8 text ({exc})") from exc

    fields, raw_body = split_frontmatter(text, source=f"{label}/{SKILL_FILE}")
    manifest = SkillManifest(fields)
    declared = manifest.fields.get("name")
    if declared is not None and not isinstance(declared, str):
        raise SkillError(
            f'{label}: frontmatter `name` must be a string, got {type(declared).__name__} — quote it (name: "{name}")'
        )
    if declared is not None and declared != name:
        raise SkillError(
            f"{label}: frontmatter name {declared!r} does not match the directory name {name!r} — the directory "
            "name is the skill's identity; rename one of them"
        )
    body = raw_body.strip("\r\n \t")
    if not body:
        raise SkillError(f"{label}: the skill has no body — the instructions go after the closing `---` line")
    if (size := len(body.encode("utf-8"))) > MAX_BODY_BYTES:
        raise SkillError(
            f"{label}: the body is {size} bytes, over the {MAX_BODY_BYTES}-byte limit — "
            "a skill is read whole into the model's context"
        )

    for key in ("description", "when_to_use"):
        value = fields.get(key)
        if value is not None and not isinstance(value, str):
            raise SkillError(f"{label}: frontmatter `{key}` must be a string, got {type(value).__name__}")
    description = " ".join((manifest.description or "").split()) or _first_markdown_line(body) or ""
    if not description:
        raise SkillError(f"{label}: `description` is missing and the body has no line to fall back on")
    if manifest.when_to_use:
        description = f"{description} {' '.join(manifest.when_to_use.split())}"
    if len(description) > MAX_LISTING_CHARS:
        raise SkillError(
            f"{label}: `description` plus `when_to_use` is {len(description)} characters, over the "
            f"{MAX_LISTING_CHARS}-character listing limit — it is a line in every turn's prompt, so say when "
            "the skill applies and leave the rest to the body"
        )
    # Touch every typed reader once so a malformed value is refused at import, not at a turn.
    try:
        for reader in (
            "arguments",
            "disable_model_invocation",
            "user_invocable",
            "allowed_tools",
            "disallowed_tools",
            "hooks",
            "paths",
            "metadata",
            "background",
            # Deployment-side, not the format's — read here for the reason the rest are:
            # a malformed marker must be refused at boot, and never mid-turn by the gate reading it.
            "restricted",
        ):
            getattr(manifest, reader)
    except SkillError as exc:
        raise SkillError(f"{label}: {exc}") from exc
    compatibility = manifest.fields.get("compatibility")
    if isinstance(compatibility, str) and len(compatibility) > 500:
        raise SkillError(f"{label}: `compatibility` is over the format's 500-character limit")

    return SkillBundle(
        name=name,
        manifest=manifest,
        description=description,
        body=body,
        skill_md=skill_md,
        files=others,
        unavailable=unavailable_behaviours(manifest, body, others),
    )


# --- zip in, zip out ---------------------------------------------------------------------------


def _normalise_member(path: str) -> str | None:
    """A zip member as a bundle-relative path, or ``None`` for a directory entry or junk."""
    path = path.replace("\\", "/")
    if path.endswith("/") or not path:
        return None
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise SkillError(f"zip member {path!r} is not a relative path inside the bundle")
    if parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
        return None
    return "/".join(parts)


def read_zip(data: bytes) -> tuple[str | None, dict[str, bytes]]:
    """``(top-level directory name or None, {path: bytes})`` from a zipped bundle.

    Accepts both shapes people produce: ``SKILL.md`` at the root, or one directory wrapping the
    whole bundle (what ``zip -r my-skill/`` makes), in which case the directory name is the
    bundle's name unless the caller names it otherwise.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError(f"not a zip file ({exc})") from exc
    members: dict[str, bytes] = {}
    total = 0
    with archive:
        for info in archive.infolist():
            rel = _normalise_member(info.filename)
            if rel is None:
                continue
            total += info.file_size
            if total > MAX_BUNDLE_BYTES or len(members) >= MAX_BUNDLE_FILES:
                raise SkillError(
                    f"the zip unpacks past the bundle limits ({MAX_BUNDLE_BYTES} bytes, {MAX_BUNDLE_FILES} files)"
                )
            members[rel] = archive.read(info)
    if not members:
        raise SkillError("the zip holds no files")
    if SKILL_FILE in members:
        return None, members
    roots = {path.split("/", 1)[0] for path in members}
    if len(roots) == 1 and all("/" in path for path in members):
        root = roots.pop()
        return root, {path.split("/", 1)[1]: data for path, data in members.items()}
    shown = ", ".join(sorted(members)[:8])
    raise SkillError(f"the zip has no {SKILL_FILE} at its root or inside one wrapping directory (members: {shown})")


_NAME_LINE_RE = re.compile(r"^name[ \t]*:[^\r\n]*", re.MULTILINE)


def rename_skill_md(skill_md: bytes, name: str) -> bytes:
    """``SKILL.md`` with its frontmatter ``name`` set to ``name``, every other byte kept.

    A file that declares no ``name`` is returned as it is: the bundle's name is its identity.
    """
    bom = b"\xef\xbb\xbf" if skill_md.startswith(b"\xef\xbb\xbf") else b""
    text = skill_md[len(bom) :].decode("utf-8")
    match = _FRONTMATTER_RE.match(text) if text.startswith("---") else None
    if match is None or match.group("meta") is None:
        return skill_md
    value = name if yaml.safe_load(name) == name else f'"{name}"'
    start, end = match.span("meta")
    meta = _NAME_LINE_RE.sub(lambda _: f"name: {value}", text[start:end], count=1)
    return bom + (text[:start] + meta + text[end:]).encode("utf-8")


def bundle_files(bundle: SkillBundle) -> dict[str, bytes]:
    """The bundle as it arrived: ``SKILL.md`` verbatim plus every other file, in path order."""
    return {SKILL_FILE: bundle.skill_md, **{path: bundle.files[path] for path in sorted(bundle.files)}}


def write_zip(name: str, files: Mapping[str, bytes]) -> bytes:
    """A zip wrapping the bundle in one ``<name>/`` directory — the shape ``read_zip`` and every
    other host unpack straight into a skills directory."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.writestr(posixpath.join(name, path), files[path])
    return buffer.getvalue()


__all__ = [
    "FORMAT_VERSION",
    "KNOWN_FIELDS",
    "MAX_BODY_BYTES",
    "MAX_BUNDLE_BYTES",
    "MAX_BUNDLE_FILES",
    "MAX_LISTING_CHARS",
    "NAME_RE",
    "SKILL_FILE",
    "TEXT_TYPES",
    "BundleFile",
    "InvocationMode",
    "SkillBundle",
    "SkillError",
    "SkillManifest",
    "UnavailableBehaviour",
    "bundle_files",
    "content_type_for",
    "invocation_mode",
    "is_text_type",
    "parse_bundle",
    "read_zip",
    "rename_skill_md",
    "split_frontmatter",
    "unavailable_behaviours",
    "validate_name",
    "write_zip",
]
