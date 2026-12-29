"""Skills: what loads, what is refused at boot, and what the model is handed.

A skill is a bundle: a directory holding one ``SKILL.md``. This file covers the **shipped**
namespace end to end — loading from disk, the boot refusal, the per-turn capability — and the
extension's declared parts. The format itself (every field, substitution, the executable parts
that never run) is ``test_skills_format.py``; personal skills through the API are
``test_skills_api.py``; the store's revision discipline is ``test_skills_store.py``.

The turn-set assertions build a ``TurnContext`` by hand, call the provider, and install the
result the way the runtime does. Prose is asserted only by the substrings that must be there.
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
from rb2.core.files import DatabaseFileStorage
from rb2.core.principal import Principal
from rb2.core.scopes import TURN_SLOT
from rb2.skills import (
    BLOCK_KIND,
    EXTENSION_ID,
    INVOKED_BLOCK_KIND,
    MAX_BODY_BYTES,
    MAX_LISTING_CHARS,
    SkillError,
    SkillsCapability,
    extension,
    load_skills,
    skills,
)
from rb2.skills.bundle import SKILL_FILE
from rb2.skills.company import CompanySkills, MirroredSkill
from rb2.skills.loader import parse_skill
from rb2.skills.service import SkillService

READ_TOOL = f"{EXTENSION_ID}__read_skill"
FILE_TOOL = f"{EXTENSION_ID}__read_skill_file"


def write_skill(root: Path, name: str, text: str, *, filename: str = "SKILL.md") -> Path:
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


def turn_context(
    user_text: str | None = None, *, principal: Principal | None = None, scopes: list[str] | None = None
) -> TurnContext:
    run_input = RunAgentInput(
        thread_id="t", run_id="r", messages=[], tools=[], context=[], state=None, forwarded_props=None
    )
    ctx = TurnContext(tenant_id="t", conversation_id="c", run_input=run_input, user_text=user_text, principal=principal)
    # What the permissions extension's hook publishes for a turn. Left alone, nothing
    # published any — the state an agent whose roster skips that extension is in, and the one a
    # restricted skill has to fail closed against.
    if scopes is not None:
        ctx.extras[TURN_SLOT] = {"scopes": scopes}
    return ctx


def capability_for(root: Path) -> SkillsCapability:
    return SkillsCapability(load_skills(root), qualifier=EXTENSION_ID, files_for=lambda db: None)  # type: ignore[arg-type,return-value]


# --- parsing: the shipped single-file case ------------------------------------------------------


def test_a_well_formed_skill_parses_to_its_parts() -> None:
    skill = parse_skill(
        "---\ndescription:   How to handle a refund.  \n---\n\n## Refunds\n\n1. Check the order.\n",
        name="refund_policy",
        source=Path("skills/refund_policy/SKILL.md"),
    )
    assert skill.name == "refund_policy"
    assert skill.description == "How to handle a refund."  # collapsed: it renders as one menu line
    assert skill.body == "## Refunds\n\n1. Check the order."  # verbatim, minus the frontmatter
    assert skill.bundle.mode == "both"  # the defaults: user and model may both invoke (decision 7)


def test_a_description_is_one_line_whatever_yaml_shape_it_was_written_in() -> None:
    skill = parse_skill(
        "---\ndescription: |\n  When the user asks for money back.\n\n  Also for   chargebacks.\n---\n\nbody\n",
        name="refund_policy",
        source=Path("SKILL.md"),
    )
    assert skill.description == "When the user asks for money back. Also for chargebacks."


def test_when_to_use_joins_the_description_under_the_formats_listing_cap() -> None:
    """The format lists ``description`` + ``when_to_use`` together and caps the pair at 1536; here
    the cap refuses rather than truncates, because a truncated menu line is chosen on text the author
    never saw."""
    skill = parse_skill(
        "---\ndescription: Refunds.\nwhen_to_use: When money is owed.\n---\n\nbody\n", name="n", source=Path("S")
    )
    assert skill.description == "Refunds. When money is owed."

    at_cap = "x" * MAX_LISTING_CHARS
    assert (
        len(parse_skill(f"---\ndescription: {at_cap}\n---\n\nbody\n", name="n", source=Path("S")).description)
        == MAX_LISTING_CHARS
    )
    with pytest.raises(SkillError, match=f"{MAX_LISTING_CHARS + 1} characters, over the {MAX_LISTING_CHARS}"):
        parse_skill(f"---\ndescription: {at_cap}x\n---\n\nbody\n", name="n", source=Path("S"))


def test_a_missing_description_falls_back_to_the_first_body_line_as_the_format_says() -> None:
    skill = parse_skill("---\nlicense: MIT\n---\n\n# Refund policy\n\nSteps.\n", name="n", source=Path("S"))
    assert skill.description == "Refund policy"

    plain = parse_skill("Just prose, no fences.\n\nMore.\n", name="n", source=Path("S"))
    assert plain.description == "Just prose, no fences."
    assert plain.body == "Just prose, no fences.\n\nMore."
    assert plain.bundle.manifest.fields == {}


def test_a_frontmatter_name_yaml_would_retype_is_refused_with_the_fix() -> None:
    with pytest.raises(SkillError, match='must be a string, got int — quote it \\(name: "2024"\\)'):
        parse_skill("---\nname: 2024\ndescription: x\n---\n\nbody\n", name="2024", source=Path("S"))


def test_the_frontmatter_name_may_be_omitted_or_must_agree_with_the_directory() -> None:
    agreeing = parse_skill(
        "---\nname: refund_policy\ndescription: x\n---\n\nbody\n", name="refund_policy", source=Path("S")
    )
    assert agreeing.name == "refund_policy"
    with pytest.raises(SkillError, match="does not match the directory name"):
        parse_skill("---\nname: other\ndescription: x\n---\n\nbody\n", name="refund_policy", source=Path("S"))


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("---\ndescription: x\n\nbody with no closing fence\n", "never closed"),
        ("---\ndescription: [unclosed\n---\n\nbody\n", "not valid YAML"),
        ("---\n- a\n- b\n---\n\nbody\n", "must be a mapping"),
        ("---\ndescription: 3\n---\n\nbody\n", "`description` must be a string"),
        ("---\ndescription: x\n---\n\n   \n", "the skill has no body"),
        ("---\ndescription: x\n---\n", "the skill has no body"),
        ("---\ndescription: '   '\n---\n\n\n", "the skill has no body"),
        ("---\nuser-invocable: maybe\n---\n\nbody\n", "must be a boolean"),
        ("---\nhooks: run-it\n---\n\nbody\n", "`hooks` must be a mapping"),
        ("---\nmetadata: [1]\n---\n\nbody\n", "`metadata` must be a mapping"),
    ],
)
def test_a_malformed_skill_is_refused_with_the_reason(text: str, reason: str) -> None:
    with pytest.raises(SkillError, match=reason):
        parse_skill(text, name="n", source=Path("skills/n/SKILL.md"))


def test_an_invalid_yaml_reason_stays_on_one_line() -> None:
    with pytest.raises(SkillError) as caught:
        parse_skill("---\ndescription: [unclosed\n---\n\nbody\n", name="n", source=Path("SKILL.md"))
    assert "\n" not in str(caught.value)
    assert "line 1, column" in str(caught.value)


def test_the_body_ceiling_is_bytes_and_is_refused_before_it_reaches_a_conversation() -> None:
    with pytest.raises(SkillError, match=f"over the {MAX_BODY_BYTES}-byte limit"):
        parse_skill(f"---\ndescription: x\n---\n\n{'a' * (MAX_BODY_BYTES + 1)}\n", name="n", source=Path("SKILL.md"))
    under = "ż" * (MAX_BODY_BYTES // 2 - 10)
    assert parse_skill(f"---\ndescription: x\n---\n\n{under}\n", name="n", source=Path("SKILL.md")).body == under


# --- the set: collected failures, deterministic order ------------------------------------------


def test_a_directory_of_skills_loads_in_name_order(tmp_path: Path) -> None:
    loaded = load_skills(two_skills(tmp_path / "skills"))
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert loaded.errors == ()
    assert bool(loaded) is True
    assert loaded.get("refund_policy") is not None
    assert loaded.get("nope") is None


def test_a_bundle_directory_loads_its_files_beside_the_skill(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    (root / "refund_policy" / "references").mkdir()
    (root / "refund_policy" / "references" / "policy.md").write_text("# Policy\n")
    (root / "refund_policy" / ".hidden").write_text("not part of the bundle")
    (root / "refund_policy" / "__pycache__").mkdir()

    loaded = load_skills(root)
    assert loaded.errors == ()
    bundle = loaded.get("refund_policy").bundle
    assert list(bundle.files) == ["references/policy.md"]
    assert [entry.content_type for entry in bundle.listing] == ["text/markdown"]


def test_no_directory_at_all_is_the_unconfigured_install(tmp_path: Path) -> None:
    unconfigured = load_skills(None)
    assert (unconfigured.root, unconfigured.skills, unconfigured.errors) == (None, (), ())
    assert not unconfigured

    missing = load_skills(tmp_path / "nowhere")
    assert not missing
    assert len(missing.errors) == 1 and "does not exist" in missing.errors[0]

    a_file = tmp_path / "SKILL.md"
    a_file.write_text("---\ndescription: x\n---\n\nbody\n")
    assert "is not a directory" in load_skills(a_file).errors[0]


def test_one_broken_skill_does_not_hide_the_others_or_the_other_problems(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    write_skill(root, "unclosed", "---\ndescription: x\n\nbody\n")
    (root / "empty_dir").mkdir()

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 2
    assert any("unclosed" in error and "never closed" in error for error in loaded.errors)
    assert any("empty_dir" in error and "no SKILL.md" in error and "found: nothing" in error for error in loaded.errors)


def test_a_skill_saved_with_a_byte_order_mark_loads_and_keeps_its_bytes(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    (root / "bom").mkdir(parents=True)
    raw = b"\xef\xbb\xbf---\ndescription: saved on windows\n---\n\nbody\n"
    (root / "bom" / "SKILL.md").write_bytes(raw)

    loaded = load_skills(root)
    assert loaded.errors == ()
    assert loaded.get("bom").description == "saved on windows"
    assert loaded.get("bom").bundle.skill_md == raw  # verbatim, mark included


def test_a_runaway_file_is_refused_by_size_without_being_read(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    write_skill(root, "huge", "---\ndescription: x\n---\n\n" + "a" * (MAX_BODY_BYTES * 4) + "\n")

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 1
    assert "bytes on disk" in loaded.errors[0] and "not read" in loaded.errors[0]


def test_a_differently_cased_skill_file_is_reported_rather_than_picked_up(tmp_path: Path) -> None:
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
    assert len(loaded.errors) == 1
    assert "is not a usable skill name" in loaded.errors[0]


def test_a_file_that_is_not_utf8_is_an_error_and_not_a_crash(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    (root / "latin1").mkdir()
    (root / "latin1" / "SKILL.md").write_bytes(b"---\ndescription: caf\xe9\n---\n\nbody\n")

    loaded = load_skills(root)
    assert loaded.names == ("refund_policy", "trip_briefing")
    assert len(loaded.errors) == 1 and "not UTF-8 text" in loaded.errors[0]


# --- the capability: the menu, the tools, the slash invocation ----------------------------------


async def test_the_turn_gets_a_menu_block_and_two_tools(tmp_path: Path) -> None:
    capability = await capability_for(two_skills(tmp_path / "skills")).for_turn(turn_context(), None)

    assert [spec.name for spec in capability.tools] == [READ_TOOL, FILE_TOOL]
    read = capability.tools[0].parameters
    assert read["properties"]["name"]["type"] == "string"
    assert read["properties"]["arguments"]["type"] == "string" and "arguments" not in read.get("required", [])
    assert [block.kind for block in capability.context] == [BLOCK_KIND]
    assert capability.context[0].placement == "system"


async def test_the_menu_names_every_skill_and_the_real_tool(tmp_path: Path) -> None:
    capability = await capability_for(two_skills(tmp_path / "skills")).for_turn(turn_context(), None)
    text = capability.render("system")

    assert "- refund_policy: When the user asks for money back." in text
    assert "- trip_briefing: The house format for a trip summary." in text
    assert f"`{READ_TOOL}`" in text
    assert capability.block(BLOCK_KIND).data.tool_name == READ_TOOL


async def test_reading_a_skill_returns_its_body_and_an_unknown_name_is_answered(tmp_path: Path) -> None:
    capability = await capability_for(two_skills(tmp_path / "skills")).for_turn(turn_context(), None)
    read = capability.tools[0].handler

    result = await read(name="refund_policy")
    assert "# Skill `refund_policy` (shipped)" in result
    assert result.rstrip().endswith("1. Check the order.")
    assert "NOT available" not in result  # nothing executable in it, nothing to warn about

    missing = await read(name="nope")
    assert missing.startswith("There is no skill named 'nope'")
    assert "refund_policy, trip_briefing" in missing


async def test_the_read_tool_treats_its_argument_as_the_models_and_not_as_truth(tmp_path: Path) -> None:
    capability = await capability_for(two_skills(tmp_path / "skills")).for_turn(turn_context(), None)
    read = capability.tools[0].handler

    assert (await read(name="  Refund_Policy ")).rstrip().endswith("1. Check the order.")
    # The declared input model refuses a non-string before the method runs, and says which argument.
    assert "invalid arguments: name: Input should be a valid string" in await read(name=["refund_policy"])
    echoed = await read(name="x" * 500)
    assert "x" * 81 not in echoed and "…" in echoed


async def test_arguments_are_substituted_into_the_body_on_read(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(
        root, "greet", "---\ndescription: Greets.\narguments: [who]\n---\n\nSay hello to $who, then $ARGUMENTS.\n"
    )
    capability = await capability_for(root).for_turn(turn_context(), None)

    result = await capability.tools[0].handler(name="greet", arguments="Ada Lovelace")
    assert "Say hello to Ada, then Ada Lovelace." in result


async def test_a_bundle_file_is_read_through_the_file_tool(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    (root / "refund_policy" / "references").mkdir()
    (root / "refund_policy" / "references" / "policy.md").write_text("# Policy\n\nThirty days.\n")
    (root / "refund_policy" / "scripts").mkdir()
    (root / "refund_policy" / "scripts" / "go.sh").write_text("echo hi\n")
    capability = await capability_for(root).for_turn(turn_context(), None)
    read, read_file = (spec.handler for spec in capability.tools)

    listing = await read(name="refund_policy")
    assert "`references/policy.md` (text/markdown" in listing and f"`{FILE_TOOL}`" in listing
    assert await read_file(name="refund_policy", path="references/policy.md") == "# Policy\n\nThirty days.\n"
    assert "never executed" in await read_file(name="refund_policy", path="scripts/go.sh")
    assert "no bundled file at that path" in await read_file(name="refund_policy", path="nope.md")
    assert "no bundled file" in await read_file(name="trip_briefing", path="references/policy.md")


async def test_a_slash_invocation_rides_ahead_of_the_user_message(tmp_path: Path) -> None:
    """The user picked the skill, so its body is a ``turn`` block — the model follows it without a
    tool call — with the arguments substituted."""
    root = tmp_path / "skills"
    write_skill(root, "brief", "---\ndescription: Brief a trip.\n---\n\nBrief the trip to $0 in $1 words.\n")
    capability = await capability_for(root).for_turn(turn_context("/brief Lisbon 200"), None)

    invoked = capability.block(INVOKED_BLOCK_KIND)
    assert invoked is not None and invoked.placement == "turn"
    assert invoked.data.name == "brief" and invoked.data.arguments == "Lisbon 200"
    text = capability.render("turn")
    assert "The user invoked the skill `/brief` with arguments `Lisbon 200`" in text
    assert "Brief the trip to Lisbon in 200 words." in text


async def test_a_slash_that_names_nothing_or_an_agent_only_skill_is_not_an_invocation(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(
        root, "hidden", "---\ndescription: Background knowledge.\nuser-invocable: false\n---\n\nSecret steps.\n"
    )
    provider = capability_for(root)

    assert (await provider.for_turn(turn_context("/nope"), None)).block(INVOKED_BLOCK_KIND) is None
    assert (await provider.for_turn(turn_context("/hidden"), None)).block(INVOKED_BLOCK_KIND) is None
    assert (await provider.for_turn(turn_context("not /hidden"), None)).block(INVOKED_BLOCK_KIND) is None
    # Agent-only: still in the model's menu and readable by the tool.
    turn = await provider.for_turn(turn_context(), None)
    assert "- hidden:" in turn.render("system")


async def test_a_slash_naming_an_application_command_does_not_invoke_the_skill(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "compact", skill_text("A skill saved before the name was reserved.", "Body."))
    provider = SkillsCapability(
        load_skills(root),
        qualifier=EXTENSION_ID,
        files_for=lambda db: None,  # type: ignore[arg-type,return-value]
        commands=frozenset({"compact"}),
    )

    turn = await provider.for_turn(turn_context("/compact the budget"), None)
    assert turn.block(INVOKED_BLOCK_KIND) is None
    assert "- compact:" in turn.render("system")


async def test_a_user_only_skill_is_off_the_menu_and_unreadable_by_the_model(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(
        root, "deploy", "---\ndescription: Deploy.\ndisable-model-invocation: true\n---\n\nShip it to $ARGUMENTS.\n"
    )
    write_skill(root, "other", skill_text())
    provider = capability_for(root)

    turn = await provider.for_turn(turn_context(), None)
    assert "- deploy:" not in turn.render("system") and "- other:" in turn.render("system")
    assert "There is no skill named 'deploy'" in await turn.tools[0].handler(name="deploy")

    picked = await provider.for_turn(turn_context("/deploy prod"), None)
    assert "Ship it to prod." in picked.render("turn")


async def test_a_skill_nobody_may_invoke_hands_the_turn_no_menu_line(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(
        root, "parked", "---\ndescription: Parked.\ndisable-model-invocation: true\nuser-invocable: false\n---\n\nx\n"
    )
    turn = await capability_for(root).for_turn(turn_context("/parked"), None)
    assert turn.block(BLOCK_KIND) is None and turn.block(INVOKED_BLOCK_KIND) is None
    assert [spec.name for spec in turn.tools] == [
        READ_TOOL,
        FILE_TOOL,
    ]  # the tools stay: a personal skill may still exist


async def test_an_agent_function_reads_the_menu_off_the_ambient_set(tmp_path: Path) -> None:
    capability = await capability_for(two_skills(tmp_path / "skills")).for_turn(turn_context(), None)
    merged = merge_capabilities([(EXTENSION_ID, capability)])
    token = set_turn_capabilities(merged)
    try:
        ambient = current_capabilities()
        assert ambient.block(BLOCK_KIND) is not None
        assert "- refund_policy:" in ambient.render("system")
        assert [spec.name for spec in ambient.tools] == [READ_TOOL, FILE_TOOL]
    finally:
        reset_turn_capabilities(token)


async def test_no_skills_means_no_tool_and_no_prompt_text() -> None:
    capability = await capability_for(None).for_turn(turn_context(), None)  # type: ignore[arg-type]
    assert not capability
    assert capability.tools == [] and capability.context == []


async def test_each_turn_gets_its_own_tool_list(tmp_path: Path) -> None:
    provider = capability_for(two_skills(tmp_path / "skills"))
    first = await provider.for_turn(turn_context(), None)
    second = await provider.for_turn(turn_context(), None)
    assert first.tools is not second.tools
    first.tools.clear()
    assert len(second.tools) == 2


# --- restricted skills: the per-turn gate --------------------------------------------


def gated_skills(root: Path) -> Path:
    """One restricted procedure and one open one, so every assertion below shows the gate acting on
    exactly the skill that declares a scope and leaving its neighbour alone."""
    write_skill(root, "refund_policy", skill_text())
    write_skill(
        root,
        "booking_change",
        "---\ndescription: Moving a booked trip.\nmetadata:\n  restricted: true\n---\n\nConfirm the fare rules.\n",
    )
    return root


def test_a_restricted_skill_declares_a_scope_and_an_open_one_does_not(tmp_path: Path) -> None:
    """Derived from the skill's own name, so the name the gate reads and the name an operator grants
    cannot drift apart — and only the restricted one appears, because a scope that gates nothing is
    a tick an operator would read as conferring access it does not confer."""
    installed = skills(gated_skills(tmp_path / "skills"))

    assert installed.scopes() == [("skills:booking_change", "Moving a booked trip.")]
    assert [skill.name for skill in installed.skill_set.restricted] == ["booking_change"]


async def test_a_restricted_skill_is_neither_listed_nor_readable_without_the_scope(tmp_path: Path) -> None:
    """Both halves, because gating one and not the other leaves a procedure the model can still
    fetch by guessing its name: the menu is what it is told exists, the tool is what it can read."""
    capability = await capability_for(gated_skills(tmp_path / "skills")).for_turn(turn_context(scopes=[]), None)

    assert "refund_policy" in capability.render("system")
    assert "booking_change" not in capability.render("system")

    read = next(spec for spec in capability.tools if spec.name == READ_TOOL)
    assert "no skill named" in (await read.handler(name="booking_change")).lower()


async def test_holding_the_scope_brings_the_skill_back(tmp_path: Path) -> None:
    capability = await capability_for(gated_skills(tmp_path / "skills")).for_turn(
        turn_context(scopes=["skills:booking_change"]), None
    )

    assert "booking_change" in capability.render("system")
    read = next(spec for spec in capability.tools if spec.name == READ_TOOL)
    assert "Confirm the fare rules." in await read.handler(name="booking_change")


async def test_a_turn_nobody_published_scopes_for_sees_only_the_open_skills(tmp_path: Path) -> None:
    """The roster case, and the fail-closed direction: an agent that does not run the permissions
    extension publishes nothing, and a restricted procedure must be withheld rather than served to
    everyone because its gate had no input."""
    capability = await capability_for(gated_skills(tmp_path / "skills")).for_turn(turn_context(), None)

    assert "refund_policy" in capability.render("system")
    assert "booking_change" not in capability.render("system")


async def test_an_open_set_is_not_rebuilt_per_turn(tmp_path: Path) -> None:
    """The cost of the gate for the overwhelming majority of projects, which is none: a set with
    nothing restricted answers the same object rather than filtering itself before every turn."""
    loaded = load_skills(two_skills(tmp_path / "skills"))

    assert loaded.permitted(None) is loaded
    assert loaded.permitted(["skills:whatever"]) is loaded


def test_a_restricted_marker_that_is_not_a_boolean_is_refused(tmp_path: Path) -> None:
    """The failure mode of guessing is a procedure served to everyone that was meant to be gated."""
    root = tmp_path / "skills"
    write_skill(root, "booking_change", "---\ndescription: d.\nmetadata:\n  restricted: maybe\n---\n\nBody.\n")

    assert any("restricted" in error for error in load_skills(root).errors)


# --- the extension: what installing it does, and what it refuses to boot with -------------------


def test_the_extension_declares_its_parts(tmp_path: Path) -> None:
    ext = skills(two_skills(tmp_path / "skills"))
    assert ext.id == EXTENSION_ID
    assert ext.capability is not None
    assert ext.skill_set.names == ("refund_policy", "trip_briefing")
    assert ext.schema is not None and [t.name for t in ext.schema.tables] == [
        "personal_skills",
        "company_skills",
        "company_adds",
        "submissions",
        "pins",
        "retired",
    ]
    assert [r.path for r in ext.routers[0].routes] == [
        "/api/skills",
        "/api/skills/skill",
        "/api/skills/file",
        "/api/skills/import",
        "/api/skills/personal",
        "/api/skills/personal/rename",
        "/api/skills/export",
        "/api/skills/personal",
        "/api/skills/company",
        "/api/skills/personal/publish",
        "/api/skills/personal/publish/check",
        "/api/skills/company/edit",
        "/api/skills/company/fork",
        "/api/skills/company/added",
        "/api/skills/company/added",
    ]
    assert "web" in ext.surfaces and ext.hooks is None
    # Static and public: personal skills exist, the format, the limits — never a skill name.
    config = ext.config()
    assert config["personal"] is True and config["publishing"] is False and "format" in config and "limits" in config
    assert "refund_policy" not in str(config)


def test_a_malformed_skill_fails_the_boot_naming_every_problem(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    write_skill(root, "unclosed", "---\ndescription: x\n\nbody\n")
    write_skill(root, "bad_bool", "---\nuser-invocable: maybe\n---\n\nbody\n")

    with pytest.raises(ValueError) as caught:
        skills(root).configure(object())
    message = str(caught.value)
    assert "unclosed" in message and "bad_bool" in message

    skills(two_skills(tmp_path / "clean")).configure(object())


def test_a_shipped_skill_with_executable_parts_boots_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "shelly", "---\ndescription: x\n---\n\nStatus: !`git status`\n")
    with caplog.at_level("WARNING", logger="serve"):
        skills(root).configure(object())
    assert any("shelly" in r.getMessage() and "not run" in r.getMessage() for r in caplog.records)


def test_the_entry_point_reads_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_SKILLS_DIR", str(two_skills(tmp_path / "skills")))
    assert extension().skill_set.names == ("refund_policy", "trip_briefing")

    monkeypatch.delenv("RAGBITS_SKILLS_DIR")
    unconfigured = extension()
    assert unconfigured.skill_set.root is None and not unconfigured.skill_set


def test_installing_the_distribution_is_what_turns_skills_on() -> None:
    from rb2.core.extension import discover_extensions

    discovered = discover_extensions()
    assert EXTENSION_ID in discovered
    assert discovered[EXTENSION_ID].capability is not None


def test_an_app_that_declares_skills_beats_the_entry_point(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import rb2

    monkeypatch.setenv("RAGBITS_SKILLS_DIR", str(two_skills(tmp_path / "mounted")))
    write_skill(tmp_path / "own", "trip_briefing", skill_text("The app's own skill.", "Body."))

    app = rb2.create_app()
    own = skills(tmp_path / "own")
    app.use(own)
    resolved = app._resolve_extensions()[EXTENSION_ID]
    assert resolved is own.as_extension()
    assert own.skill_set.names == ("trip_briefing",)


def test_a_configured_directory_with_no_skills_warns_rather_than_refuses(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    empty = tmp_path / "skills"
    empty.mkdir()
    with caplog.at_level("WARNING", logger="serve"):
        skills(empty).configure(object())
    assert any("no skills found" in record.getMessage() for record in caplog.records)


def test_a_shipped_skill_named_like_an_application_command_fails_the_start(tmp_path: Path) -> None:
    root = two_skills(tmp_path / "skills")
    with pytest.raises(ValueError, match="trip_briefing: a built-in command has this name"):
        skills(root, commands=["trip_briefing"]).configure(object())


def test_a_malformed_skill_is_logged_even_where_nothing_calls_configure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = two_skills(tmp_path / "skills")
    write_skill(root, "unclosed", "---\ndescription: x\n\nbody\n")
    with caplog.at_level("ERROR", logger="serve"):
        ext = skills(root)
    assert ext.skill_set.names == ("refund_policy", "trip_briefing")
    assert any("never closed" in record.getMessage() for record in caplog.records)


# --- the console's tools and the tools' annotations ---------------------------------


def test_the_skill_tools_are_titled_read_only_and_grouped(tmp_path: Path) -> None:
    capability = capability_for(two_skills(tmp_path / "skills"))

    annotations = {tool.name: tool.annotations for tool in capability._descriptors}

    assert {name: (a.title, a.group, a.read_only) for name, a in annotations.items()} == {
        "skills__read_skill": ("Read skill", "Skills", True),
        "skills__read_skill_file": ("Read skill file", "Skills", True),
    }


@pytest.mark.asyncio
async def test_the_console_lists_the_skill_tools_and_binds_them_over_the_open_shipped_skills(tmp_path: Path) -> None:
    installed = skills(gated_skills(tmp_path / "skills"))
    catalog = installed.console_tools

    listed = [tool.wire() for tool in await catalog.tools()]
    read = await catalog.bind("skills__read_skill", "op@example.com")

    assert [(tool["name"], tool["title"], tool["read_only"], tool["confirm"]) for tool in listed] == [
        ("skills__read_skill", "Read skill", True, False),
        ("skills__read_skill_file", "Read skill file", True, False),
    ]
    assert "Check the order." in await read.raw_handler(name="refund_policy")
    # The operator holds no skills:{name} scope here, so a restricted skill is not there for them.
    assert "There is no skill named" in await read.raw_handler(name="booking_change")


# --- company skills in the turn ------------------------------------------------------------------


def mirrored_skill(name: str, description: str = "Company procedure.") -> MirroredSkill:
    text = f"---\ndescription: {description}\n---\n\nCompany body of {name}.\n".encode()
    return MirroredSkill(name, {SKILL_FILE: text, "references/notes.md": b"company notes"}, f"skills/{name}")


async def company_turn(
    db, tenant: str, shipped_root: Path, *, user_text: str | None = None
) -> tuple[SkillsCapability, TurnContext, SkillService]:
    files = DatabaseFileStorage(db)
    capability = SkillsCapability(load_skills(shipped_root), qualifier=EXTENSION_ID, files_for=lambda _db: files)
    principal = Principal(user_id="alice", tenant_key=tenant)
    return capability, turn_context(user_text, principal=principal), SkillService(db, files)


async def test_bare_name_resolves_personal_then_company_then_shipped(db, tenant: str, tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "refund_policy", skill_text())
    write_skill(root, "both", skill_text())
    company = mirrored_skill("both")
    await CompanySkills(SkillService(db, DatabaseFileStorage(db))).sync(tenant, "core", "c1", [company])
    capability, ctx, service = await company_turn(db, tenant, root)

    catalog = await capability.catalog_for(ctx, db)
    assert catalog.resolve("both").namespace == "company"
    assert catalog.resolve("shipped/both").namespace == "shipped"
    assert catalog.resolve("company/both").namespace == "company"

    await service.import_files(tenant, "alice", "both", company.files)
    catalog = await capability.catalog_for(ctx, db)
    assert catalog.resolve("both").namespace == "personal"
    assert catalog.resolve("company/both").revision is not None


async def test_menu_qualifies_personal_and_company_clash(db, tenant: str, tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "refund_policy", skill_text())
    company = mirrored_skill("review")
    await CompanySkills(SkillService(db, DatabaseFileStorage(db))).sync(
        tenant, "core", "c1", [company, mirrored_skill("unique")]
    )
    capability, ctx, service = await company_turn(db, tenant, root)
    await service.import_files(tenant, "alice", "review", company.files)

    text = (await capability.for_turn(ctx, db)).render("system")

    assert "- personal/review:" in text and "- company/review:" in text
    assert "- review:" not in text
    assert "- unique:" in text and "- refund_policy:" in text


async def test_turn_menu_has_core_and_added_contrib_only(db, tenant: str, tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "refund_policy", skill_text())
    files = DatabaseFileStorage(db)
    company = CompanySkills(SkillService(db, files))
    await company.sync(tenant, "core", "c1", [mirrored_skill("core_one")])
    await company.sync(tenant, "contrib", "c2", [mirrored_skill("added_one"), mirrored_skill("not_added")])
    await company.add(tenant, "alice", "added_one")
    capability, ctx, _ = await company_turn(db, tenant, root)

    names = {skill.name for skill in (await capability.catalog_for(ctx, db)).skills if skill.namespace == "company"}

    assert names == {"core_one", "added_one"}


async def test_read_skill_file_of_company_skill_reads_pinned_revision(db, tenant: str, tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "refund_policy", skill_text())
    company = CompanySkills(SkillService(db, DatabaseFileStorage(db)))
    await company.sync(tenant, "core", "c1", [mirrored_skill("review")])
    capability, ctx, _ = await company_turn(db, tenant, root)
    turn = await capability.for_turn(ctx, db)
    read_file = next(tool.handler for tool in turn.tools if tool.name == FILE_TOOL)

    assert await read_file(name="review", path="references/notes.md") == "company notes"
    changed = MirroredSkill(
        "review", {SKILL_FILE: mirrored_skill("review").files[SKILL_FILE], "references/notes.md": b"new notes"}, "x"
    )
    await company.sync(tenant, "core", "c2", [changed])

    assert await read_file(name="review", path="references/notes.md") == "company notes"
