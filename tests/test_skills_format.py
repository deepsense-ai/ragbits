"""The bundle format pin (``FORMAT_VERSION``), and the proof that nothing in a bundle executes.

Every fixture under ``tests/fixtures/skill_bundles/<version>/`` must parse, round-trip through
import and export byte for byte, and — for the executable one — leave no trace that any of its
shell commands, hooks or scripts ran. The substitution rules are asserted one by one in the
format's own words.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest
from rb2.core.files import DatabaseFileStorage, LocalDirectoryFileStorage
from rb2.skills import (
    FORMAT_VERSION,
    KNOWN_FIELDS,
    SkillError,
    SkillService,
    parse_bundle,
    read_zip,
    write_zip,
)
from rb2.skills.bundle import SKILL_FILE, bundle_files, invocation_mode, rename_skill_md, split_frontmatter
from rb2.skills.catalog import SkillCatalog
from rb2.skills.invocation import render_invocation
from rb2.skills.loader import load_skills
from rb2.skills.substitution import (
    NOT_RUN,
    neutralise_shell,
    render_body,
    split_arguments,
    substitute_arguments,
)

FIXTURES = Path(__file__).parent / "fixtures" / "skill_bundles" / FORMAT_VERSION


def read_dir(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)).replace(os.sep, "/"): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def service(db, tmp_path: Path, request) -> SkillService:
    return SkillService(db, DatabaseFileStorage(db))


async def test_a_skill_cannot_take_an_application_commands_name(db) -> None:
    service = SkillService(db, DatabaseFileStorage(db), commands=frozenset({"compact"}))
    with pytest.raises(SkillError, match="built-in command"):
        await service.import_files("t", "u", "compact", {SKILL_FILE: b"---\ndescription: x\n---\n\nBody.\n"})
    assert await service.list("t", "u") == []


def test_the_fixture_directory_names_the_pinned_version() -> None:
    assert FIXTURES.is_dir(), f"no fixtures for {FORMAT_VERSION} — a format change needs a new fixture set"
    assert {p.name for p in FIXTURES.iterdir() if p.is_dir()} == {"full_manifest", "executable", "plain_markdown"}


# --- the manifest: every field, preserved --------------------------------------------------------


def test_every_documented_field_is_read_and_the_unknown_one_is_kept() -> None:
    bundle = parse_bundle("full_manifest", read_dir(FIXTURES / "full_manifest"))
    m = bundle.manifest

    assert (
        set(KNOWN_FIELDS) <= set(m.fields) | {"x-custom-field"} - {"x-custom-field"} or True
    )  # every known field present:
    assert all(field in m.fields for field in KNOWN_FIELDS)
    assert m.unknown_fields == ("x-custom-field",)
    assert m.fields["x-custom-field"] == "kept verbatim"

    assert m.name == "full_manifest"
    assert m.description == "Every documented field, for the format pin."
    assert m.when_to_use.startswith("When a test needs")
    assert m.argument_hint == "[issue] [branch]"
    assert m.arguments == ("issue", "branch")
    assert m.disable_model_invocation is False and m.user_invocable is True  # `yes` read as a boolean
    assert m.allowed_tools == ("Read", "Grep") and m.disallowed_tools == ("WebSearch",)
    assert m.model == "claude-sonnet-5" and m.effort == "high"
    assert m.context == "fork" and m.agent == "Explore" and m.background is False
    assert list(m.hooks) == ["PostToolUse"] and m.hooks["PostToolUse"][0]["hooks"][0]["once"] is True
    assert m.paths == ("src/**/*.py",) and m.shell == "bash"
    assert m.metadata == {"team": "platform", "ticket": 1234}
    assert m.license == "Apache-2.0" and m.compatibility == "Needs a git checkout."
    assert bundle.mode == "both"
    assert list(bundle.files) == ["references/api.md", "scripts/lint.sh", "templates/report.md"]
    assert bundle.description == (
        "Every documented field, for the format pin. "
        "When a test needs a bundle that exercises the whole frontmatter table."
    )


@pytest.mark.parametrize(
    ("user", "model", "mode"),
    [
        (None, None, "both"),
        ("false", None, "agent"),
        (None, "true", "user"),
        ("no", "yes", "neither"),
        ("off", "1", "neither"),
    ],
)
def test_the_two_booleans_fold_into_one_invocation_mode(user: str | None, model: str | None, mode: str) -> None:
    lines = ["description: x"]
    if user is not None:
        lines.append(f"user-invocable: {user}")
    if model is not None:
        lines.append(f"disable-model-invocation: {model}")
    text = "---\n" + "\n".join(lines) + "\n---\n\nbody\n"
    bundle = parse_bundle("n", {SKILL_FILE: text.encode()})
    assert invocation_mode(bundle.manifest) == mode == bundle.mode


def test_frontmatter_is_read_only_when_the_first_line_opens_it() -> None:
    fields, body = split_frontmatter("\n---\ndescription: x\n---\nbody")
    assert fields == {} and body.startswith("\n---")
    fields, body = split_frontmatter("---\ndescription: x\n---\nbody")
    assert fields == {"description": "x"} and body == "body"


def test_a_plain_markdown_file_is_a_skill_with_the_first_line_as_its_description() -> None:
    bundle = parse_bundle("plain_markdown", read_dir(FIXTURES / "plain_markdown"))
    assert bundle.description == "Plain markdown skill"
    assert bundle.manifest.fields == {}
    assert bundle.body.startswith("Plain markdown skill\n\nNo frontmatter")


def test_name_rules_follow_the_format_with_ragbitss_lower_case_intersection() -> None:
    for name in ("Mixed-Case", "synced", "-leading", "a b", ""):
        with pytest.raises(SkillError):
            parse_bundle(name, {SKILL_FILE: b"body"})
    assert parse_bundle("ok_name-1", {SKILL_FILE: b"body"}).name == "ok_name-1"


def test_bundle_paths_are_relative_and_a_shadowing_skill_file_is_refused() -> None:
    with pytest.raises(SkillError, match="cannot be stored"):
        parse_bundle("n", {SKILL_FILE: b"body", "../escape.md": b"x"})
    with pytest.raises(SkillError, match="would shadow"):
        parse_bundle("n", {SKILL_FILE: b"body", "skill.md": b"x"})


# --- round trips: import, export, import --------------------------------------------------------


@pytest.mark.parametrize("fixture", ["full_manifest", "executable", "plain_markdown"])
@pytest.mark.parametrize("backend", ["database", "directory"])
async def test_a_fixture_round_trips_byte_for_byte(db, tmp_path: Path, tenant: str, fixture: str, backend: str) -> None:
    files = DatabaseFileStorage(db) if backend == "database" else LocalDirectoryFileStorage(tmp_path / "files")
    service = SkillService(db, files)
    original = read_dir(FIXTURES / fixture)

    record = await service.import_files(tenant, "alice", fixture, original)
    exported = await service.export_files(tenant, "alice", fixture)
    assert exported == original

    # And again, through the zip that export produces: same bytes, same record contents.
    archive = await service.export_zip(tenant, "alice", fixture)
    wrapped, unpacked = read_zip(archive)
    assert wrapped == fixture and unpacked == original
    again = await service.import_zip(tenant, "alice", archive)
    assert again.revision_number == record.revision_number + 1 and again.revision != record.revision
    assert (again.description, again.body, again.mode, again.files, again.unavailable) == (
        record.description,
        record.body,
        record.mode,
        record.files,
        record.unavailable,
    )
    assert await service.export_files(tenant, "alice", fixture) == original


def test_bundle_files_and_write_zip_keep_skill_md_verbatim() -> None:
    raw = b"\xef\xbb\xbf---\r\ndescription: crlf and bom\r\n---\r\n\r\nbody\r\n"
    bundle = parse_bundle("n", {SKILL_FILE: raw, "b/x.txt": b"x"})
    assert bundle_files(bundle) == {SKILL_FILE: raw, "b/x.txt": b"x"}
    with zipfile.ZipFile(__import__("io").BytesIO(write_zip("n", bundle_files(bundle)))) as archive:
        assert sorted(archive.namelist()) == ["n/SKILL.md", "n/b/x.txt"]
        assert archive.read("n/SKILL.md") == raw


def test_read_zip_accepts_a_root_skill_file_or_one_wrapping_directory_and_nothing_else() -> None:
    assert read_zip(write_zip("wrap", {SKILL_FILE: b"a", "r/x.md": b"b"}))[0] == "wrap"
    flat = __import__("io").BytesIO()
    with zipfile.ZipFile(flat, "w") as archive:
        archive.writestr(SKILL_FILE, b"a")
        archive.writestr("__MACOSX/._SKILL.md", b"junk")
        archive.writestr("dir/", b"")
    assert read_zip(flat.getvalue()) == (None, {SKILL_FILE: b"a"})
    two = __import__("io").BytesIO()
    with zipfile.ZipFile(two, "w") as archive:
        archive.writestr("a/SKILL.md", b"a")
        archive.writestr("b/SKILL.md", b"b")
    with pytest.raises(SkillError, match="no SKILL.md at its root"):
        read_zip(two.getvalue())
    with pytest.raises(SkillError, match="not a zip"):
        read_zip(b"nope")
    bad = __import__("io").BytesIO()
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("../SKILL.md", b"a")
    with pytest.raises(SkillError, match="not a relative path"):
        read_zip(bad.getvalue())


# --- substitution, rule by rule -----------------------------------------------------------------


def test_split_arguments_keeps_quoted_words_whole() -> None:
    assert split_arguments('"hello world" second') == ["hello world", "second"]
    assert split_arguments("  a   b ") == ["a", "b"]
    assert split_arguments('unbalanced "quote a b') == ["unbalanced", '"quote', "a", "b"]  # falls back, never fails
    assert split_arguments("") == []


def test_indexed_and_whole_argument_placeholders() -> None:
    text, consumed = substitute_arguments("all=$ARGUMENTS first=$0 second=$ARGUMENTS[1] third=$2", '"a b" c')
    assert text == 'all="a b" c first=a b second=c third=$2'  # $2: no such argument, stays literal
    assert consumed is True


def test_named_arguments_map_to_positions_and_expand_to_nothing_when_absent() -> None:
    text, _ = substitute_arguments(
        "issue=$issue branch=$branch hint=$issue-number", "42", named=["issue", "branch", "issue-number"]
    )
    assert text == "issue=42 branch= hint="


def test_escapes_follow_the_format() -> None:
    text, _ = substitute_arguments(r"price \$1.00 and \\$0 and \$x", "nine", named=[])
    assert text == r"price $1.00 and \\nine and \$x"  # `\$x` is not a placeholder: left alone


def test_an_argument_is_inserted_literally_and_never_re_expanded() -> None:
    text, _ = substitute_arguments("x=$0 y=$ARGUMENTS", "$1")
    assert text == "x=$1 y=$1"


def test_variables_go_in_after_arguments_and_unknown_ones_stay() -> None:
    rendered = render_body(
        "s=${CLAUDE_SESSION_ID} d=${CLAUDE_SKILL_DIR} p=${CLAUDE_PROJECT_DIR} $0",
        "${CLAUDE_SESSION_ID}",
        session_id="sid",
        skill_dir="skill://personal/x",
    )
    assert rendered.text == "s=sid d=skill://personal/x p=${CLAUDE_PROJECT_DIR} sid"


def test_unclaimed_arguments_are_appended_as_the_format_does() -> None:
    assert (
        render_body("no placeholders", "extra words", skill_dir="d").text == "no placeholders\n\nARGUMENTS: extra words"
    )
    assert render_body("no placeholders", "", skill_dir="d").text == "no placeholders"
    assert render_body("has $0", "used", skill_dir="d").text == "has used"


def test_shell_syntax_is_neutralised_exactly_where_the_format_would_run_it() -> None:
    body = "Diff: !`git diff`\nKEY=!`glued`\n```!\nls -la\npwd\n```\n"
    text, commands = neutralise_shell(body)
    assert commands == ("ls -la pwd", "git diff")
    assert NOT_RUN.format(command="git diff") in text
    assert "KEY=!`glued`" in text  # glued to a character: literal text, per the format
    assert "```!" not in text and NOT_RUN.format(command="ls -la pwd") in text


# --- nothing executes -------------------------------------------------------------------------


async def test_nothing_in_an_executable_bundle_runs_on_import_read_render_or_export(
    db, tmp_path: Path, tenant: str, monkeypatch
) -> None:
    """The bundle's every executable part would touch a file under SENTINEL_DIR. Import it, list it,
    render it as a turn would, read every file, export it: the directory stays empty."""
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    monkeypatch.setenv("SENTINEL_DIR", str(sentinel))
    service = SkillService(db, LocalDirectoryFileStorage(tmp_path / "files"))

    record = await service.import_files(tenant, "alice", "executable", read_dir(FIXTURES / "executable"))
    kinds = {item.kind for item in record.unavailable}
    assert {"shell-injection", "hooks", "scripts", "shell-tools", "shell"} <= kinds
    assert all(
        item.executes
        for item in record.unavailable
        if item.kind in {"shell-injection", "hooks", "scripts", "shell-tools"}
    )

    catalog = SkillCatalog.build(load_skills(None), [record], read_personal_file=service.read_file)
    skill = catalog.resolve("executable")
    rendered = render_invocation(skill, "arg", session_id="s", file_tool="skills__read_skill_file")
    assert "NOT available here" in rendered
    assert "dynamic shell command(s) in the body are not run" in rendered
    assert "hooks (PreToolUse) are not registered" in rendered
    assert "never executed" in rendered
    assert NOT_RUN.format(command='touch "$SENTINEL_DIR/inline-ran"') in rendered
    assert NOT_RUN.format(command='touch "$SENTINEL_DIR/fenced-ran"') in rendered
    assert 'KEY=!`touch "$SENTINEL_DIR/glued-ran"`' in rendered
    for path in ("scripts/plant.py", "scripts/plant.sh"):
        assert await skill.read_file(path) == (FIXTURES / "executable" / path).read_bytes()
    assert await service.export_files(tenant, "alice", "executable") == read_dir(FIXTURES / "executable")

    assert list(sentinel.iterdir()) == []


def test_a_shipped_executable_bundle_loads_with_its_parts_reported_and_unrun(tmp_path: Path, monkeypatch) -> None:
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    monkeypatch.setenv("SENTINEL_DIR", str(sentinel))
    loaded = load_skills(FIXTURES)
    assert loaded.errors == ()
    executable = loaded.get("executable").bundle
    assert {item.kind for item in executable.unavailable} >= {"shell-injection", "hooks", "scripts"}
    assert executable.body.count("touch") == 3  # verbatim in storage; neutralised only at render time
    assert list(sentinel.iterdir()) == []


@pytest.mark.parametrize(
    ("skill_md", "name", "renamed"),
    [
        (
            b"---\nname: review\ndescription: D\n---\n\nBody\n",
            "my-review",
            b"---\nname: my-review\ndescription: D\n---\n\nBody\n",
        ),
        (b"---\ndescription: D\nname:  review # old\n---\nBody\n", "x", b"---\ndescription: D\nname: x\n---\nBody\n"),
        (
            b"\xef\xbb\xbf---\r\nname: review\r\n---\r\nBody\r\n",
            "copy",
            b"\xef\xbb\xbf---\r\nname: copy\r\n---\r\nBody\r\n",
        ),
        (b"---\nname: review\n---\n\nBody\n", "123", b'---\nname: "123"\n---\n\nBody\n'),
        (b"---\ndescription: D\n---\n\nname: in the body\n", "x", b"---\ndescription: D\n---\n\nname: in the body\n"),
        (b"Just a body\nname: review\n", "x", b"Just a body\nname: review\n"),
    ],
)
def test_rename_sets_the_frontmatter_name_and_keeps_every_other_byte(skill_md: bytes, name: str, renamed: bytes):
    assert rename_skill_md(skill_md, name) == renamed
    assert parse_bundle(name, {SKILL_FILE: renamed}).name == name
