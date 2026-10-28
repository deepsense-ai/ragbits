"""The Slack channel's interaction shapes (ADR 0178): the thread's confirmation summary as Block Kit
names the tool and what the agent says it will do, escaped, never the tool's arguments; an interrupt
whose ``response_schema`` is a choice is offered as a pick-list read back by index against the
schema, so an edited value names nothing; anything else is said to need answering elsewhere."""

from __future__ import annotations

import json

from ag_ui.core import Interrupt
from rb2.slack.interactions import (
    ANSWER_CHOICE,
    ANSWER_ELSEWHERE,
    BUILTIN_ACTIONS,
    DECLINE_ANSWER,
    FOLLOW_UP,
    choice_control,
    choice_token,
    choices_of,
    confirmation_blocks,
    is_approval,
    read_choice,
)

APPROVAL = Interrupt(
    id="i1",
    reason="tool_call",
    message="Send <!channel> the summary",
    metadata={"tool_name": "post", "arguments": {"token": "xoxp-secret"}},
)
PICK = Interrupt(
    id="i2",
    reason="choose",
    message="Which seat?",
    response_schema={"type": "object", "properties": {"seat": {"enum": ["aisle", "window"]}}},
)
FREE_TEXT = Interrupt(id="i3", reason="ask", message="Your passport number?", response_schema={"type": "string"})


def test_the_confirmation_summary_names_the_tool_escaped_and_never_its_arguments() -> None:
    blocks = confirmation_blocks([APPROVAL])
    dumped = json.dumps(blocks, ensure_ascii=False)
    assert "*post* — Send &lt;!channel&gt; the summary" in dumped
    assert "xoxp-secret" not in dumped and ANSWER_ELSEWHERE not in dumped


def test_an_answer_slack_cannot_collect_is_sent_elsewhere_linked_only_when_told() -> None:
    assert ANSWER_ELSEWHERE in json.dumps(confirmation_blocks([FREE_TEXT]), ensure_ascii=False)
    assert "<https://agent.example/|" in json.dumps(
        confirmation_blocks([FREE_TEXT], project_url="https://agent.example/")
    )
    assert ANSWER_ELSEWHERE not in json.dumps(confirmation_blocks([PICK]), ensure_ascii=False)


def test_which_interrupts_are_approvals_and_which_are_choices() -> None:
    assert is_approval(APPROVAL) and not is_approval(PICK) and not is_approval(FREE_TEXT)
    assert choices_of(PICK) == ("seat", ["aisle", "window"])
    assert choices_of(Interrupt(id="b", reason="ask", response_schema={"type": "boolean"})) == (None, [True, False])
    assert choices_of(FREE_TEXT) is None
    two = {"type": "object", "properties": {"a": {"enum": [1]}, "b": {"enum": [2]}}}
    assert choices_of(Interrupt(id="x", reason="ask", response_schema=two)) is None


def test_a_pick_is_read_back_by_index_against_the_schema() -> None:
    blocks = choice_control("tok", PICK)
    assert blocks is not None and choice_control("tok", FREE_TEXT) is None
    select, decline = blocks[1]["elements"]
    assert select["action_id"] == ANSWER_CHOICE and ANSWER_CHOICE in BUILTIN_ACTIONS
    assert (decline["action_id"], decline["value"]) == (DECLINE_ANSWER, "tok")
    assert [o["value"] for o in select["options"]] == ["tok:0", "tok:1"]
    action = {"selected_option": select["options"][1]}
    assert choice_token(action) == "tok"
    assert read_choice(PICK.response_schema, action) == {"seat": "window"}
    assert read_choice(PICK.response_schema, {"selected_option": {"value": "tok:7"}}) is None
    assert read_choice(PICK.response_schema, {"selected_option": {"value": "tok:window"}}) is None
    assert read_choice({"type": "boolean"}, {"selected_option": {"value": "t:1"}}) is False


def test_the_thread_summary_cannot_mention_the_channel() -> None:
    from rb2.slack.interactions import confirmation_summary

    summary = confirmation_summary([APPROVAL])
    assert "<!channel>" not in summary and "&lt;!channel&gt;" in summary
    assert "xoxp-secret" not in summary


def test_decline_links_the_web_app_only_when_told() -> None:
    from rb2.slack.interactions import decline_control

    assert "https://" not in json.dumps(decline_control("tok"))
    linked = json.dumps(decline_control("tok", project_url="https://agent.example/"))
    assert "<https://agent.example/|the project's web app>" in linked
    ((button,),) = [block["elements"] for block in decline_control("tok") if block["type"] == "actions"]
    assert (button["action_id"], button["value"]) == (DECLINE_ANSWER, "tok")


def test_follow_ups_are_numbered_buttons_whose_value_names_only_an_index() -> None:
    from rb2.slack.interactions import followup_control, is_follow_up, picked

    questions = [f"Question {i} " + "x" * 100 for i in range(7)]
    (_, actions) = followup_control("tok", questions)
    buttons = actions["elements"]
    assert len(buttons) == 5 and all(len(b["text"]["text"]) <= 75 for b in buttons)
    assert [b["value"] for b in buttons] == [f"tok:{i}" for i in range(5)]
    assert len({b["action_id"] for b in buttons}) == 5 and all(is_follow_up(b["action_id"]) for b in buttons)
    assert not is_follow_up(FOLLOW_UP) and not is_follow_up("ragbits_slack_follow_up_x")
    assert picked({"value": "tok:3"}) == ("tok", 3) and picked({"value": "tok:three"}) is None
