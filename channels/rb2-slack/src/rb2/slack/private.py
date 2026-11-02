"""Private personal work from a shared thread (ADR 0214): the asker, and only the asker, takes a
question from a location's thread to their own DM, where it runs as *them*; and they alone decide whether
an exact text of the answer is posted back.

The two executions never meet. The location's turn ran as the location and knew nothing of the person's
resources. The private turn is a new conversation the *person* owns, in their own DM with the bot,
started with nothing but the question they themselves asked in the thread — no location transcript, no
location memory, no location tool output — and run as their principal, with their connections and memory,
held to the same checks a DM is (linked, the link's scope, not deactivated) at the moment of the
click. What it finds stays in the DM.

Sharing is a separate, explicit act: the DM shows the exact text that would be posted — the private
answer itself, nothing summarised behind the person's back — with *Share in #location* and *Keep
private*. Sharing re-checks the person and the location, and posts exactly that text in the thread as a
message of the bot's, with who shared it. It is never a turn of the location: the location's conversation,
history and memory never contain it, and the agent in the thread never reads it back (the channel
feeds a location's turn only the message it answers) — automatically, at least: someone may quote it, or
ask the agent to remember it, later. A share is recorded in ``slack/private_shares``.
"""

from __future__ import annotations

from typing import Any

from .blocks import escape_mrkdwn

#: The asker's offer after a location's answer, and its refusal.
ASK_PRIVATELY = "ragbits_slack_ask_privately"
NOT_PRIVATELY = "ragbits_slack_not_privately"
#: The person's decision in their DM about the private answer.
SHARE_PRIVATE = "ragbits_slack_share_private"
KEEP_PRIVATE = "ragbits_slack_keep_private"

#: The ``kind`` of a pending row behind the offer, and behind the share decision.
PRIVATE_START = "private_start"
PRIVATE_SHARE = "private_share"

#: The most one share posts — one section's plain text.
MAX_SHARE = 2900

OFFER_PROMPT = (
    "Only you can see this. Want me to look into this privately, as you — with your own ragbits access and "
    "connections? Only you will see what I find, in our direct messages, and nothing goes into this thread "
    "unless you choose to share it."
)
PRIVATE_OFF = "Private follow-ups are turned off here now, so nothing was started or posted."
OFFER_DECLINED = "Okay — nothing private was started."
OFFER_EXPIRED = "This offer expired or was already used — ask me again in the thread."
STARTED = "Working on it privately, as you, in our direct messages."
DM_HEADER = "Privately, as you — about your question in {location}:\n>{question}"
SHARE_PROMPT = "Share this in {location}? Exactly this text would be posted, nothing else:"
SHARE_TOO_LONG = "This answer is too long to share as it is. Ask me for a shorter one in this thread, and share that."
SHARED = "Shared in {location}."
KEPT = "Kept private. Nothing was posted to {location}."
SHARE_EXPIRED = "This share expired or was already decided — nothing was posted."
SHARE_REFUSED = "I couldn't share it: {reason} Nothing was posted."
SHARE_UNCONFIRMED = (
    "I couldn't confirm whether it was posted in {location} — Slack didn't answer. Check the thread before "
    "sharing it again; this button won't post it twice."
)
SHARED_NOTE = (
    "Shared by <@{user}> from their private conversation with me. Not automatically added to {location}'s "
    "conversation or memory."
)


def offer_control(token: str) -> list[dict[str, Any]]:
    """The asker's offer, ephemeral in the location's thread."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": OFFER_PROMPT}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Ask privately, as me"},
                    "style": "primary",
                    "action_id": ASK_PRIVATELY,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "No thanks"},
                    "action_id": NOT_PRIVATELY,
                    "value": token,
                },
            ],
        },
    ]


def share_control(token: str, location: str, text: str) -> list[dict[str, Any]]:
    """The share decision in the person's DM: the exact text, as plain text, and the two buttons."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": SHARE_PROMPT.format(location=escape_mrkdwn(location))}},
        {"type": "section", "text": {"type": "plain_text", "text": text, "emoji": False}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Share in the thread"},
                    "style": "primary",
                    "action_id": SHARE_PRIVATE,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Keep private"},
                    "action_id": KEEP_PRIVATE,
                    "value": token,
                },
            ],
        },
    ]


def shared_blocks(text: str, user: str, location: str) -> list[dict[str, Any]]:
    """What a share posts in the thread: exactly the text, as plain text, and where it came from."""
    return [
        {"type": "section", "text": {"type": "plain_text", "text": text, "emoji": False}},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": SHARED_NOTE.format(user=user, location=escape_mrkdwn(location))}],
        },
    ]


__all__ = [
    "ASK_PRIVATELY",
    "KEEP_PRIVATE",
    "NOT_PRIVATELY",
    "PRIVATE_SHARE",
    "PRIVATE_START",
    "SHARE_PRIVATE",
    "SHARE_UNCONFIRMED",
    "offer_control",
    "share_control",
    "shared_blocks",
]
