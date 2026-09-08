"""Skills: what loads, what is refused at boot, and what the model is handed (ADR 0075).

A skill is a directory holding one ``SKILL.md``. The feature's whole risk sits in two places, and
this file is split along them:

* **Loading** is where a mistake is cheap if it is caught and expensive if it is not. A malformed
  skill that loads anyway is a menu one entry short — the agent silently does not know something its
  author believes it knows — so every refusal has its own case here, and ``load_skills`` collects
  them rather than stopping at the first, because one restart should show the whole list.
* **The capability** is where the design lives: the name-and-description menu rides the system
  prompt, the bodies stay behind ``skills__read_skill``. The assertions that matter are that the
  prompt names the *real* qualified tool, that an unknown name is answered rather than raised, and
  that an install with no skills configured hands the model nothing at all.

The turn-set assertions follow the pattern
``tests/test_serve_annotations.py::test_before_labels_ride_the_turn_capability`` — build a
``TurnContext`` by hand, call the provider, install the result the way the runtime does. Prose is
asserted only by the substrings that must be there (names, descriptions, the tool name), so the
wording stays editable.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ag_ui.core import RunAgentInput
from rb2.core.adapter import TurnContext
from rb2.core.capability import (
    current_capabilities,
    merge_capabilities,
    reset_turn_capabilities,
    set_turn_capabilities,
)
from rb2.skills import (
    BLOCK_KIND,
    EXTENSION_ID,
    MAX_BODY_BYTES,
    MAX_DESCRIPTION_CHARS,
    SkillError,
    SkillsCapability,
    extension,
    load_skills,
    skills,
)
from rb2.skills.loader import parse_skill

TOOL_NAME = f"{EXTENSION_ID}__read_skill"


def write_skill(root: Path, name: str, text: str, *, filename: str = "SKILL.md") -> Path:
    """One skill directory on disk. Real files, because reading them is the parser's whole job."""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(text, encoding="utf-8")
    return directory


def skill_text(description: str = "When the user asks for money back.", body: str = "1. Check the order.") -> str:
    return f"---\ndescription: {description}\n---\n\n{body}\n"


def two_skills(root: Path) -> Path:
    write_skill(root, "refund_policy", skill_text())
    write_skill(root, "trip_briefing", skill_text("The house format for a trip summary.", "Dates, then cost."))
    return root


def turn_context() -> TurnContext:
    run_input = RunAgentInput(
        thread_id="t", run_id="r", messages=[], tools=[], context=[], state=None, forwarded_props=None
    )
    return TurnContext(tenant_id="t", conversation_id="c", run_input=run_input)


# --- parsing: every refusal is its own case ----------------------------------------------------


def test_a_well_formed_skill_parses_to_its_three_parts() -> None:
    skill = parse_skill(
        "---\ndescription:   How to handle a refund.  \n---\n\n## Refunds\n\n1. Check the order.\n",
        name="refund_policy",
        source=Path("skills/refund_policy/SKILL.md"),
    )
    assert skill.name == "refund_policy"
    assert skill.description == "How to handle a refund."  # stripped: it renders as one menu line
    assert skill.body == "## Refunds\n\n1. Check the order."  # verbatim, minus the frontmatter


def test_a_description_is_one_line_whatever_yaml_shape_it_was_written_in() -> None:
    """The menu renders ``- name: description``; a block scalar's interior newlines would break the
    next skill off the list, on every turn. Collapsed at parse time, so the renderer never sees one."""
    skill = parse_skill(
        "---\ndescription: |\n  When the user asks for money back.\n\n  Also for   chargebacks.\n---\n\nbody\n",
        name="refund_policy",
        source=Path("SKILL.md"),
    )
    assert skill.description == "When the user asks for money back. Also for chargebacks."


def test_the_description_has_a_ceiling_because_it_rides_every_turn() -> None:
    """The body is capped because it enters the context when asked for; the description is in the
    system prompt of every turn, so it is the field that needs the cap more."""
    at_cap = "x" * MAX_DESCRIPTION_CHARS
    assert len(parse_skill(f"---\ndescription: {at_cap}\n---\n\nbody\n", name="n", source=Path("S")).description) == (
        MAX_DESCRIPTION_CHARS
    )
    with pytest.raises(SkillError, match=f"{MAX_DESCRIPTION_CHARS + 1} characters, over the {MAX_DESCRIPTION_CHARS}"):
        parse_skill(f"---\ndescription: {at_cap}x\n---\n\nbody\n", name="n", source=Path("S"))


def test_a_frontmatter_name_yaml_would_retype_is_refused_with_the_fix() -> None:
    """YAML reads a bare ``2024`` as an integer, so a directory called ``2024`` could never declare
    its own name; the message says to quote it rather than silently coercing."""
    with pytest.raises(SkillError, match='must be a string, got int — quote it \\(name: "2024"\\)'):
        parse_skill("---\nname: 2024\ndescription: x\n---\n\nbody\n", name="2024", source=Path("S"))


def test_the_frontmatter_name_may_be_omitted_or_must_agree_with_the_directory() -> None:
    """The directory name is the identity; a second spelling is only allowed to repeat it."""
    agreeing = parse_skill(
        "---\nname: refund_policy\ndescription: x\n---\n\nbody\n", name="refund_policy", source=Path("SKILL.md")
    )
    assert agreeing.name == "refund_policy"

    with pytest.raises(SkillError, match="does not match the directory name"):
        parse_skill("---\nname: other\ndescription: x\n---\n\nbody\n", name="refund_policy", source=Path("SKILL.md"))


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("just prose, no fences\n", "no YAML frontmatter"),
        ("---\ndescription: x\n\nbody with no closing fence\n", "no YAML frontmatter"),
        ("---\ndescription: [unclosed\n---\n\nbody\n", "not valid YAML"),
        ("---\n- a\n- b\n---\n\nbody\n", "must be a mapping"),
        ("---\ntitle: nope\n---\n\nbody\n", "`description` is missing or empty"),
        ("---\n---\n\nbody\n", "`description` is missing or empty"),  # empty block: what it lacks, not "no frontmatter"
        ("---\ndescription: '   '\n---\n\nbody\n", "`description` is missing or empty"),
        ("---\ndescription: 3\n---\n\nbody\n", "`description` is missing or empty"),
        ("---\ndescription: x\n---\n\n   \n", "the skill has no body"),
        ("---\ndescription: x\n---\n", "the skill has no body"),
    ],
)
def test_a_malformed_skill_is_refused_with_the_reason(text: str, reason: str) -> None:
    with pytest.raises(SkillError, match=reason):
        parse_skill(text, name="n", source=Path("skills/n/SKILL.md"))


def test_an_invalid_yaml_reason_stays_on_one_line() -> None:
    """PyYAML's own message is four lines with a caret under the column — unreadable inside a boot
    failure that lists every broken skill at once. The line and column survive; the layout does not."""
    with pytest.raises(SkillError) as caught:
        parse_skill("---\ndescription: [unclosed\n---\n\nbody\n", name="n", source=Path("SKILL.md"))
    assert "\n" not in str(caught.value)
    assert "line 1, column" in str(caught.value)


def test_the_body_ceiling_is_bytes_and_is_refused_before_it_reaches_a_conversation() -> None:
    """The cap exists because a body is read whole into the model's context; measuring characters
    would let a multi-byte body through at twice the size it claims."""
    with pytest.raises(SkillError, match=f"over the {MAX_BODY_BYTES}-byte limit"):
        parse_skill(f"---\ndescription: x\n---\n\n{'a' * (MAX_BODY_BYTES + 1)}\n", name="n", source=Path("SKILL.md"))

    under = "ż" * (MAX_BODY_BYTES // 2 - 10)  # two bytes each, still under
    assert parse_skill(f"---\ndescription: x\n---\n\n{under}\n", name="n", source=Path("SKILL.md")).body == under


# --- the set: collected failures, deterministic order ------------------------------------------


def test_a_directory_of_skills_loads_in_name_order(tmp_path: Path) -> None:
    loaded = load_skills(two_skills(tmp_path / "skills"))
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert loaded.errors == ()
    assert bool(loaded) is True
    assert loaded.get("refund_policy") is not None
    assert loaded.get("nope") is None


def test_no_directory_at_all_is_the_unconfigured_install(tmp_path: Path) -> None:
    """``None`` is "nobody asked for skills" and is silent; a path that does not exist is a mistake
    somebody made and says so."""
    unconfigured = load_skills(None)
    assert (unconfigured.root, unconfigured.skills, unconfigured.errors) == (None, (), ())
    assert not unconfigured

    missing = load_skills(tmp_path / "nowhere")
    assert not missing
    assert len(missing.errors) == 1 and "does not exist" in missing.errors[0]

    # Pointed at the SKILL.md instead of the directory holding it — a different mistake, said
    # differently, because "does not exist" about a file that plainly exists reads as a bug.
    a_file = tmp_path / "SKILL.md"
    a_file.write_text("---\ndescription: x\n---\n\nbody\n")
    assert "is not a directory" in load_skills(a_file).errors[0]


def test_one_broken_skill_does_not_hide_the_others_or_the_other_problems(tmp_path: Path) -> None:
    """Every problem in one pass: a boot failure a developer restarts into three times is three
    round trips to learn what one message could have said."""
    root = two_skills(tmp_path / "skills")
    write_skill(root, "no_frontmatter", "just prose\n")
    (root / "empty_dir").mkdir()

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 2
    assert any("no_frontmatter" in error and "no YAML frontmatter" in error for error in loaded.errors)
    assert any("empty_dir" in error and "no SKILL.md" in error and "found: nothing" in error for error in loaded.errors)


def test_a_skill_saved_with_a_byte_order_mark_loads(tmp_path: Path) -> None:
    """Windows editors prepend a BOM to UTF-8; read as ``utf-8-sig`` it is stripped, read as
    ``utf-8`` it would fail the ``---`` anchor and be refused for "no frontmatter"."""
    root = tmp_path / "skills"
    (root / "bom").mkdir(parents=True)
    (root / "bom" / "SKILL.md").write_bytes(b"\xef\xbb\xbf---\ndescription: saved on windows\n---\n\nbody\n")

    loaded = load_skills(root)
    assert loaded.errors == ()
    assert loaded.get("bom").description == "saved on windows"


def test_a_runaway_file_is_refused_by_size_without_being_read(tmp_path: Path) -> None:
    """A body over the cap is refused either way; this pins that a file far over it is refused on
    ``stat`` alone, so a 100 MB mistake is not read, matched and re-encoded first."""
    root = two_skills(tmp_path / "skills")
    write_skill(root, "huge", "---\ndescription: x\n---\n\n" + "a" * (MAX_BODY_BYTES * 4) + "\n")

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 1
    assert "bytes on disk" in loaded.errors[0] and "not read" in loaded.errors[0]


def test_a_differently_cased_skill_file_is_reported_rather_than_picked_up(tmp_path: Path) -> None:
    """Checked against the directory listing, not ``is_file()``: on a case-insensitive filesystem
    ``skill.md`` answers to ``SKILL.md``, so the same tree would load on a developer's machine and be
    one skill short in the Linux container."""
    root = tmp_path / "skills"
    write_skill(root, "refund_policy", skill_text(), filename="skill.md")

    loaded = load_skills(root)
    assert loaded.names == ()
    assert "no SKILL.md" in loaded.errors[0] and "found: skill.md" in loaded.errors[0]


def test_directories_that_are_not_skills_are_passed_over_or_named(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    (root / ".hidden").mkdir()
    (root / "__pycache__").mkdir()
    (root / "loose.md").write_text("not a directory")
    write_skill(root, "Not A Skill", skill_text())

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 1  # the dotted and dunder directories and the loose file are silent
    assert "is not a usable skill name" in loaded.errors[0]


# --- the capability: the menu, and the tool behind it -------------------------------------------


async def test_the_turn_gets_a_menu_block_and_one_read_tool(tmp_path: Path) -> None:
    loaded = load_skills(two_skills(tmp_path / "skills"))
    capability = await SkillsCapability(loaded, qualifier=EXTENSION_ID).for_turn(turn_context(), None)

    assert [spec.name for spec in capability.tools] == [TOOL_NAME]
    assert capability.tools[0].parameters["properties"]["name"]["type"] == "string"
    assert [(block.kind, block.placement) for block in capability.context] == [(BLOCK_KIND, "system")]


async def test_the_menu_names_every_skill_and_the_real_tool(tmp_path: Path) -> None:
    """The prompt must name the tool core actually built. A literal in the prose is a second place
    for the qualified name to be written, and the model would eventually be told to call something
    that does not exist."""
    loaded = load_skills(two_skills(tmp_path / "skills"))
    capability = await SkillsCapability(loaded, qualifier=EXTENSION_ID).for_turn(turn_context(), None)

    prompt = merge_capabilities([(EXTENSION_ID, capability)]).render("system")
    assert TOOL_NAME in prompt
    # Named by its ending, not in full: Claude's edge republishes capability tools through an
    # in-process MCP server, so the model there is offered `mcp__capabilities__skills__read_skill`.
    # A prompt promising the bare name was watched costing a live turn a wrong call and a search.
    assert f"ends in `{TOOL_NAME}`" in prompt
    for skill in loaded.skills:
        assert f"- {skill.name}: {skill.description}" in prompt
    assert "1. Check the order." not in prompt  # bodies stay behind the tool


async def test_reading_a_skill_returns_its_body_and_an_unknown_name_is_answered(tmp_path: Path) -> None:
    """An unknown name is a tool *result*, not a failure: the model can act on being told which
    names exist, and a raise would cost the turn a retry to learn less."""
    loaded = load_skills(two_skills(tmp_path / "skills"))
    capability = await SkillsCapability(loaded, qualifier=EXTENSION_ID).for_turn(turn_context(), None)
    read = capability.tools[0].handler

    assert await read(name="refund_policy") == "1. Check the order."

    answer = await read(name="refund-policy")
    assert "no skill named" in answer
    assert "refund_policy" in answer and "trip_briefing" in answer


async def test_the_read_tool_treats_its_argument_as_the_models_and_not_as_truth(tmp_path: Path) -> None:
    """The argument is LLM output. A stray space or capital is forgiven (names are lower-case by
    construction, so nothing is lost); a huge or mistyped one is answered briefly rather than
    reflected whole into the context."""
    loaded = load_skills(two_skills(tmp_path / "skills"))
    capability = await SkillsCapability(loaded, qualifier=EXTENSION_ID).for_turn(turn_context(), None)
    read = capability.tools[0].handler

    assert await read(name=" Trip_Briefing ") == "Dates, then cost."

    reflected = await read(name="Z" * 50_000)
    assert len(reflected) < 300 and "…" in reflected

    mistyped = await read(name=None)
    assert "must be a string" in mistyped and "refund_policy" in mistyped


async def test_an_agent_function_reads_the_menu_off_the_ambient_set(tmp_path: Path) -> None:
    """The block carries structured data, not only prose, so agent code reads the values the same
    set the prompt was rendered from (ADR 0038)."""
    loaded = load_skills(two_skills(tmp_path / "skills"))
    capability = await SkillsCapability(loaded, qualifier=EXTENSION_ID).for_turn(turn_context(), None)

    assert current_capabilities().block(BLOCK_KIND) is None  # outside a served turn
    token = set_turn_capabilities(capability)
    try:
        menu = current_capabilities().block(BLOCK_KIND).data
        assert menu.tool_name == TOOL_NAME
        assert menu.entries == tuple((skill.name, skill.description) for skill in loaded.skills)
    finally:
        reset_turn_capabilities(token)


async def test_no_skills_means_no_tool_and_no_prompt_text() -> None:
    """An installed-but-unconfigured deployment must not show the model a tool whose only possible
    answer is "there is no skill named …"."""
    capability = await SkillsCapability(load_skills(None), qualifier=EXTENSION_ID).for_turn(turn_context(), None)
    assert not capability
    assert capability.tools == [] and capability.context == []


async def test_each_turn_gets_its_own_tool_list(tmp_path: Path) -> None:
    """``merge_capabilities`` appends into its own list; handing out one shared mutable list would
    let a consumer that trims it empty every later turn."""
    provider = SkillsCapability(load_skills(two_skills(tmp_path / "skills")), qualifier=EXTENSION_ID)
    first = await provider.for_turn(turn_context(), None)
    first.tools.clear()
    assert len((await provider.for_turn(turn_context(), None)).tools) == 1


# --- the extension: what installing it does, and what it refuses to boot with -------------------


def test_the_extension_declares_one_part(tmp_path: Path) -> None:
    ext = skills(two_skills(tmp_path / "skills"))
    assert ext.id == EXTENSION_ID
    assert ext.capability is not None
    assert ext.skill_set.names == ("refund_policy", "trip_briefing")
    # No storage, no routes, no surface, and nothing on the unauthenticated /api/config.
    assert (ext.schema, ext.routers, ext.config, ext.hooks, ext.surfaces) == (None, [], None, None, {})


def test_a_malformed_skill_fails_the_boot_naming_every_problem(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    write_skill(root, "no_frontmatter", "just prose\n")
    write_skill(root, "no_description", "---\ntitle: nope\n---\n\nbody\n")

    with pytest.raises(ValueError) as caught:
        skills(root).configure(object())
    message = str(caught.value)
    assert "no_frontmatter" in message and "no_description" in message

    skills(two_skills(tmp_path / "clean")).configure(object())  # a clean set boots


def test_the_entry_point_reads_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``RAGBITS_SKILLS_DIR`` is the deployment's half of the same declaration ``app.use(skills(...))``
    makes in code, so skills can be mounted into a served app that never declared any."""
    monkeypatch.setenv("RAGBITS_SKILLS_DIR", str(two_skills(tmp_path / "skills")))
    assert extension().skill_set.names == ("refund_policy", "trip_briefing")

    monkeypatch.delenv("RAGBITS_SKILLS_DIR")
    unconfigured = extension()
    assert unconfigured.skill_set.root is None and not unconfigured.skill_set


def test_installing_the_distribution_is_what_turns_skills_on() -> None:
    """The entry point is the whole installation contract: no app code, no registration call."""
    from rb2.core.extension import discover_extensions

    discovered = discover_extensions()
    assert EXTENSION_ID in discovered
    assert discovered[EXTENSION_ID].capability is not None


def test_an_app_that_declares_skills_beats_the_entry_point(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``app.use`` overrides by id, so an app shipping its own skills is not overruled by whatever a
    deployment happened to mount."""
    import rb2

    monkeypatch.setenv("RAGBITS_SKILLS_DIR", str(two_skills(tmp_path / "mounted")))
    write_skill(tmp_path / "own", "trip_briefing", skill_text("The app's own skill.", "Body."))

    app = rb2.create_app()
    app.use(skills(tmp_path / "own"))
    resolved = app._resolve_extensions()[EXTENSION_ID]
    assert resolved.skill_set.names == ("trip_briefing",)


def test_a_file_that_is_not_utf8_is_an_error_and_not_a_crash(tmp_path: Path) -> None:
    """A skill is prose somebody wrote in an editor; one saved in the wrong encoding is a mistake to
    report beside the others, not an exception that takes the whole load down."""
    root = two_skills(tmp_path / "skills")
    (root / "latin1").mkdir()
    (root / "latin1" / "SKILL.md").write_bytes(b"---\ndescription: caf\xe9\n---\n\nbody\n")

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 1 and "not UTF-8 text" in loaded.errors[0]


def test_a_configured_directory_with_no_skills_warns_rather_than_refuses(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The app asked for skills and has none — worth saying out loud, and not a reason to refuse to
    serve: an empty directory is a deployment that has not written its first skill yet."""
    empty = tmp_path / "skills"
    empty.mkdir()

    with caplog.at_level("WARNING", logger="serve"):
        skills(empty).configure(object())
    assert any("no skills found" in record.getMessage() for record in caplog.records)


def test_a_malformed_skill_is_logged_even_where_nothing_calls_configure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``configure`` is core's gate for an app built through ``RagbitsApp.fastapi()`` and nothing
    else, so the bare ``build_fastapi_app`` path would drop a broken skill without a word. The log
    line at load time is that path's only signal."""
    root = two_skills(tmp_path / "skills")
    write_skill(root, "no_frontmatter", "just prose\n")

    with caplog.at_level("ERROR", logger="serve"):
        ext = skills(root)
    assert ext.skill_set.names == ("refund_policy", "trip_briefing")
    assert any("no YAML frontmatter" in record.getMessage() for record in caplog.records)
