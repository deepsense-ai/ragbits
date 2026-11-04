"""[ADR 0228] A confirmation in Slack reads as the application's own card does."""

from types import SimpleNamespace

import pytest
from rb2.slack.interactions import (
    CANCEL_TOOL,
    CONFIRM_TOOL,
    card_blocks,
    card_title,
    confirmation_blocks,
    confirmation_control,
)

SEND = SimpleNamespace(
    id="int-1",
    reason="tool_call",
    response_schema=None,
    message='Approve send_slack_message({"destination":"C0CE6NB0LRL","message":"Hi"})?',
    metadata={
        "tool_name": "send_slack_message",
        "details": {
            "kind": "slack_message",
            "title": "Post a message in C0CE6NB0LRL",
            "slack_ids": ["C0CE6NB0LRL"],
            "where": "Slack",
            "actor": "alice@example.com",
            "message": "Web flow check, *please* ignore.",
            "notice": "Everyone in the channel can see it.",
            "confirm_label": "Send message",
            "decline_label": "Don't send",
        },
    },
)


def _text(blocks):
    return "\n".join(
        str(b.get("text", {}).get("text", "")) + "".join(str(e.get("text", "")) for e in b.get("elements", []))
        for b in blocks
    )


def test_a_card_says_what_where_as_whom_and_the_message_never_the_arguments():
    text = _text(card_blocks(SEND))
    assert "Post a message in <#C0CE6NB0LRL>" in text  # an id the card names shows as the channel
    assert "Slack · as alice@example.com" in text
    assert "> Web flow check, _please_ ignore." in text  # as Slack will show it
    assert "Everyone in the channel can see it." in text
    assert "send_slack_message" not in text and "destination" not in text


def test_a_single_card_has_no_generic_heading_and_its_buttons_carry_its_labels():
    assert "confirmation before I go on" not in _text(confirmation_blocks([SEND]))
    (actions,) = confirmation_control("tok", [SEND])
    labels = [(e["action_id"], e["text"]["text"], e["value"]) for e in actions["elements"]]
    assert labels == [(CONFIRM_TOOL, "Send message", "tok"), (CANCEL_TOOL, "Don't send", "tok")]


def test_an_interrupt_without_a_card_still_says_what_it_is_under_a_heading():
    bare = SimpleNamespace(id="i", reason="tool_call", response_schema=None, message="Book it?", metadata={})
    text = _text(confirmation_blocks([bare]))
    assert "confirmation before I go on" in text and "Book it?" in text
    (actions,) = confirmation_control("tok", [bare])
    assert [e["text"]["text"] for e in actions["elements"]] == ["Confirm", "Cancel"]


def test_a_destructive_card_gets_a_danger_button():
    delete = SimpleNamespace(
        **{**SEND.__dict__, "metadata": {"details": {"title": "Delete the event", "destructive": True}}}
    )
    (actions,) = confirmation_control("tok", [delete])
    assert actions["elements"][0]["style"] == "danger"


def test_a_decided_cards_title_names_its_channel_and_person_not_their_ids():
    assert (
        card_title("Post in C0CE6NB0LRL and message U0A2B7R82PR", ["C0CE6NB0LRL", "U0A2B7R82PR"])
        == "Post in <#C0CE6NB0LRL> and message <@U0A2B7R82PR>"
    )


@pytest.mark.parametrize(
    "title", ["Send the CONFIDENTIAL report to UNIVERSITY", "Pay invoice U2024000123 for C2024INV01"]
)
def test_only_ids_the_card_names_are_shown_as_mentions(title):
    assert card_title(title) == title
