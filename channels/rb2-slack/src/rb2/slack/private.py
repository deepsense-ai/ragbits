"""The asker's own access from a shared thread (ADR 0214, ADR 0227): the asker, and only the asker, has
their question answered as *them*, sees the answer alone, and decides whether exactly that is posted.

The offer is made only when the location's turn needed the asker's own access: it emitted
``access.personal_required`` with what it needed, or a connection the location does not hold
(``connections.required``). The asker alone sees *Allow with review* / *Always allow with review* /
*Don't allow*; nobody's access is used before they allow it.

The two executions never meet. The location's turn ran as the location and knew nothing of the person's
resources. The private turn is a new conversation the *person* owns, started with nothing but the
question they asked — no location transcript, memory or tool output — run as their principal, with their
connections and memory, held to the checks a DM is (linked, the link's scope, not deactivated) at the
moment of the click. Nothing of it is posted: its answer is shown to the person alone, ephemerally, in
the thread they asked in.

Sharing is a separate, explicit act on that exact answer — rendered as a reply is — with *Share in the
thread* and *Keep private*. Sharing re-checks the person and the location, and posts exactly that answer
as a message of the bot's, with who shared it. It is never a turn of the location: the location's
conversation, history and memory never contain it, and the agent in the thread never reads it back
automatically. A share is recorded in ``slack/private_shares``.
"""

from __future__ import annotations

from typing import Any

from .blocks import MarkdownConverter, defuse_broadcasts, escape_mrkdwn
from .i18n import tr

#: The asker's offer after a location's answer, and its refusal.
ASK_PRIVATELY = "ragbits_slack_ask_privately"
NOT_PRIVATELY = "ragbits_slack_not_privately"
#: *Always allow with review* on the offer, and *Ask me every time* in the Home tab (ADR 0227).
ALWAYS_PRIVATELY = "ragbits_slack_always_privately"
ASK_EVERY_TIME = "ragbits_slack_ask_every_time"
#: The person's decision about the private answer.
SHARE_PRIVATE = "ragbits_slack_share_private"
KEEP_PRIVATE = "ragbits_slack_keep_private"

#: The CUSTOM event a location's turn emits when answering its asker needs their own access — a person's
#: data, or a tool only a person holds — with ``{"reason": "..."}``: what is needed, for the asker (ADR 0227).
PERSONAL_ACCESS_EVENT = "access.personal_required"

#: The ``kind`` of a pending row behind the offer, and behind the share decision.
PRIVATE_START = "private_start"
PRIVATE_SHARE = "private_share"

#: The most one share posts, and the most blocks its answer may take (the buttons need room).
MAX_SHARE = 2900
MAX_ANSWER_BLOCKS = 45

OFFER_PROMPT = "{need} Want me to answer with your own access? Only you will see the answer until you share it."
#: What the asker sees instead of the offer once they chose *Always allow with review*.
AUTO_STARTED = "{need} Answering with your own access, as you chose. Only you will see it until you share it."
#: What an asker whose Slack account is not linked is told instead of the offer.
CONNECT_FIRST = "{need} To let me use your own access here, connect your Slack account to {app} first."
#: What the offer says is needed when the turn named nothing more specific.
NEED_UNNAMED = "This needs your own access."
PRIVATE_OFF = "Answering with your own access is turned off here now, so nothing was started or posted."
OFFER_DECLINED = "Okay, I didn't use your access."
OFFER_EXPIRED = "This offer expired or was already used. Ask me again in the thread."
STARTED = "Working on it with your access…"
NEEDS_DM = "That needs your confirmation, which I can only ask for in our direct messages. Ask me there to finish it."
PRIVATE_FAILED = "I couldn't finish that with your access. Nothing was posted."
SHARE_PROMPT = "Share it in the thread?"
SHARE_TOO_LONG = "This answer is too long to share as it is. Ask me for a shorter one."
SHARE_EXPIRED = "This share expired or was already decided. Nothing was posted."
SHARE_REFUSED = "I couldn't share it: {reason} Nothing was posted."
SHARE_UNCONFIRMED = (
    "I couldn't confirm whether it was posted in {location}, because Slack didn't answer. Check the thread "
    "before sharing it again; this button won't post it twice."
)
SHARED_NOTE = "Shared by <@{user}>"


def offer_prompt(needs: list[str], *, template: str | None = None) -> str:
    """The offer's words in the turn's language: what the location's turn needed, or the asker's access.
    ``template`` is an already translated text with ``{need}``; the offer itself by default."""
    need = " ".join(escape_mrkdwn(" ".join(n.split())) for n in needs if n.strip()) or tr(NEED_UNNAMED)
    return (template or tr(OFFER_PROMPT)).format(need=need)


def offer_control(token: str, prompt: str) -> list[dict[str, Any]]:
    """The asker's offer, ephemeral in the location's thread."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": prompt}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Allow with review")},
                    "style": "primary",
                    "action_id": ASK_PRIVATELY,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Always allow with review")},
                    "action_id": ALWAYS_PRIVATELY,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Don't allow")},
                    "action_id": NOT_PRIVATELY,
                    "value": token,
                },
            ],
        },
    ]


def answer_blocks(text: str) -> list[dict[str, Any]] | None:
    """The answer as a normal reply renders it — Markdown as Slack blocks, broadcasts defused — or
    ``None`` when it would not fit one message."""
    blocks, cut = MarkdownConverter.to_blocks_checked(defuse_broadcasts(text))
    return None if cut or not blocks or len(blocks) > MAX_ANSWER_BLOCKS else blocks


def share_control(token: str, answer: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The share decision, to the person alone: the exact answer, rendered, and the two buttons."""
    return [
        {"type": "context", "elements": [{"type": "mrkdwn", "text": tr(SHARE_PROMPT)}]},
        *answer,
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Share in the thread")},
                    "style": "primary",
                    "action_id": SHARE_PRIVATE,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Keep private")},
                    "action_id": KEEP_PRIVATE,
                    "value": token,
                },
            ],
        },
    ]


def shared_blocks(answer: list[dict[str, Any]], user: str) -> list[dict[str, Any]]:
    """What a share posts in the thread: exactly the answer the person saw, and who shared it."""
    return [*answer, {"type": "context", "elements": [{"type": "mrkdwn", "text": tr(SHARED_NOTE).format(user=user)}]}]


__all__ = [
    "CONNECT_FIRST",
    "ALWAYS_PRIVATELY",
    "ASK_EVERY_TIME",
    "ASK_PRIVATELY",
    "KEEP_PRIVATE",
    "NOT_PRIVATELY",
    "PERSONAL_ACCESS_EVENT",
    "PRIVATE_SHARE",
    "PRIVATE_START",
    "SHARE_PRIVATE",
    "SHARE_UNCONFIRMED",
    "offer_control",
    "offer_prompt",
    "answer_blocks",
    "share_control",
    "shared_blocks",
]
