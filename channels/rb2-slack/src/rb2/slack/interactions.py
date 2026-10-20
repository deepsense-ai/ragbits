"""Slack's interactivity half: the buttons the channel posts, and what a click on one does (ADR 0178).

Slack posts a click to the app's *Interactivity Request URL* — ``POST /slack/interactions`` — as a
form-encoded ``payload`` field, signed like an event (``X-Slack-Signature``), and wants a ``200``
within three seconds; the click is handled on a task of the channel's own after that, as a message is.
A ``block_actions`` payload is dispatched by each action's ``action_id``: the channel's own buttons
(``ragbits_slack_*``) first, then whatever an application's listeners registered (``listeners.py``).

The buttons the channel posts all go to the asker alone, as ephemeral messages, and every one is
re-checked on the click as well: Slack signs that a payload came from Slack, not that a button's
``value`` is the one the channel wrote — a client can send any value it likes. So a value either
carries an HMAC under the signing secret (the delete button — stateless) or is an opaque token for
state kept in the channel's store (the confirmation and memory buttons). An ephemeral message cannot
be edited with ``chat.update``; it is answered through the click's ``response_url``, which replaces
it — buttons and all — with the outcome.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any
from urllib.parse import parse_qs

from .client import SlackClient

logger = logging.getLogger("serve")

#: The channel's own action ids — a listener may not register one of these.
DELETE_ANSWER = "ragbits_slack_delete_answer"
CONFIRM_TOOL = "ragbits_slack_confirm"
CANCEL_TOOL = "ragbits_slack_cancel"
REMEMBER = "ragbits_slack_remember"
FORGET = "ragbits_slack_no_thanks"
BUILTIN_ACTIONS = frozenset({DELETE_ANSWER, CONFIRM_TOOL, CANCEL_TOOL, REMEMBER, FORGET})

#: The ``kind`` of a pending row behind a Confirm / Cancel pair, and behind Remember / No thanks.
CONFIRM = "confirm"
MEMORY = "memory"

DELETE_PROMPT = "Only you can see this. Delete my answer above if it shouldn't stay in the channel."
DELETED = "Deleted."
ALREADY_GONE = "That answer is already gone."
NOT_THE_ASKER = "Only the person who asked can do that."
UNRECOGNISED = "I couldn't tell which answer that was."
CONFIRMATION_NEEDED = "This needs your confirmation before I go on:"
CONFIRM_PROMPT = "Only you can see this. Confirm so I can run it, or cancel."
CONFIRMATION_EXPIRED = "This confirmation expired or was already answered — ask me again."
CONFIRMED = "Confirmed — running it now…"
DECLINED = "Cancelled — I won't do that."
MEMORY_PROMPT = "Only you can see this. Want me to remember this about you for next time?"
MEMORY_SAVED = "Saved to your memory:"
MEMORY_DISMISSED = "Okay, I won't remember that."
MEMORY_EXPIRED = "This suggestion expired or was already answered — nothing was saved."
MEMORY_REFUSED = "I couldn't save that to your memory — nothing was stored."


def parse_payload(body: bytes) -> dict[str, Any] | None:
    """The interaction in a form-encoded ``payload=<json>`` body; ``None`` when it is not one."""
    try:
        fields = parse_qs(body.decode("utf-8"), strict_parsing=False)
        payload = json.loads(fields["payload"][0])
    except (UnicodeDecodeError, KeyError, IndexError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def payload_team(payload: dict[str, Any]) -> str | None:
    """The workspace an interaction came from — the trust boundary, as for an event."""
    team = payload.get("team") or {}
    user = payload.get("user") or {}
    return (team.get("id") if isinstance(team, dict) else None) or (
        user.get("team_id") if isinstance(user, dict) else None
    )


def clicker(payload: dict[str, Any]) -> str | None:
    user = payload.get("user") or {}
    return user.get("id") if isinstance(user, dict) else None


# --- the delete button ----------------------------------------------------------------------------


def delete_value(secret: str, channel: str, ts: str, asker: str) -> str:
    """The delete button's value: where the answer is and who may delete it, signed — stateless,
    and useless to anyone who edits it."""
    target = f"{channel}:{ts}:{asker}"
    return f"{target}:{_mac(secret, target)}"


def read_delete_value(secret: str, value: str) -> tuple[str, str, str] | None:
    """``(channel, ts, asker)`` from a delete button's value, or ``None`` when it is not one the
    channel signed."""
    target, sep, mac = value.rpartition(":")
    parts = target.split(":")
    if not sep or len(parts) != 3 or not all(parts) or not hmac.compare_digest(mac, _mac(secret, target)):
        return None
    return parts[0], parts[1], parts[2]


def delete_control(value: str) -> list[dict[str, Any]]:
    """The ephemeral control offered to the asker under an answer in a shared channel: a danger
    button behind Slack's own confirmation dialog."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": DELETE_PROMPT}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Delete answer"},
                    "style": "danger",
                    "action_id": DELETE_ANSWER,
                    "value": value,
                    "confirm": {
                        "title": {"type": "plain_text", "text": "Delete this answer?"},
                        "text": {"type": "mrkdwn", "text": "This removes the answer from the channel for everyone."},
                        "confirm": {"type": "plain_text", "text": "Delete"},
                        "deny": {"type": "plain_text", "text": "Keep"},
                    },
                }
            ],
        },
    ]


async def delete_answer(client: SlackClient, secret: str, payload: dict[str, Any], action: dict[str, Any]) -> None:
    """Delete the answer a delete button names — when the person clicking is the one it was
    offered to. The answer leaves Slack; the conversation keeps its turn (the web UI still has it)."""
    response_url = str(payload.get("response_url") or "")
    target = read_delete_value(secret, str(action.get("value") or ""))
    if target is None:
        logger.warning("Slack: a delete click carried a value the channel did not sign")
        await _respond(client, response_url, UNRECOGNISED)
        return
    channel, ts, asker = target
    if clicker(payload) != asker:
        await _respond(client, response_url, NOT_THE_ASKER, replace_original=False)
        return
    try:
        await client.delete_message(channel=channel, ts=ts)
    except Exception as exc:
        logger.info("Slack: deleting answer %s in %s did nothing: %s", ts, channel, exc)
        await _respond(client, response_url, ALREADY_GONE)
        return
    await _respond(client, response_url, DELETED)


# --- tool confirmation ------------------------------------------------------------------------------


def confirmation_summary(interrupts: list[Any]) -> str:
    """What the turn stopped for, posted in the thread: one line per interrupt — the tool and what
    the agent says it will do (``Interrupt.metadata`` as the ragbits adapter fills it, ADR 0005)."""
    lines = []
    for interrupt in interrupts:
        metadata = getattr(interrupt, "metadata", None) or {}
        tool = metadata.get("tool_name") if isinstance(metadata, dict) else None
        message = getattr(interrupt, "message", None) or getattr(interrupt, "reason", None) or "an action"
        lines.append(f"• *{tool}* — {message}" if tool else f"• {message}")
    return CONFIRMATION_NEEDED + "\n" + "\n".join(lines)


def confirmation_control(token: str) -> list[dict[str, Any]]:
    """The asker's Confirm / Cancel pair; both values are the one opaque token."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": CONFIRM_PROMPT}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Confirm"},
                    "style": "primary",
                    "action_id": CONFIRM_TOOL,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Cancel"},
                    "action_id": CANCEL_TOOL,
                    "value": token,
                },
            ],
        },
    ]


# --- memory -----------------------------------------------------------------------------------------


def memory_summary(header: str, contents: list[str]) -> str:
    return header + "\n" + "\n".join(f"• {content}" for content in contents)


def memory_control(token: str, contents: list[str]) -> list[dict[str, Any]]:
    """The asker's Remember this / No thanks under what the turn proposed to remember. Ephemeral is
    the point: what would be kept about someone is nobody else's business."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": memory_summary(MEMORY_PROMPT, contents)}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Remember this"},
                    "style": "primary",
                    "action_id": REMEMBER,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "No thanks"},
                    "action_id": FORGET,
                    "value": token,
                },
            ],
        },
    ]


async def respond(client: SlackClient, response_url: str, text: str, *, replace_original: bool = True) -> None:
    """Answer a click through its ``response_url`` — best-effort, never raising."""
    await _respond(client, response_url, text, replace_original=replace_original)


async def _respond(client: SlackClient, response_url: str, text: str, *, replace_original: bool = True) -> None:
    if not response_url:
        return
    try:
        await client.respond(response_url, text=text, replace_original=replace_original)
    except Exception:
        logger.warning("Slack: answering an interaction failed", exc_info=True)


def _mac(secret: str, message: str) -> str:
    # Domain-separated from Slack's own request signature, which is keyed by the same secret.
    return hmac.new(secret.encode(), b"rb2-slack/delete-answer:" + message.encode(), hashlib.sha256).hexdigest()[:32]


__all__ = [
    "BUILTIN_ACTIONS",
    "CANCEL_TOOL",
    "CONFIRM_TOOL",
    "DELETE_ANSWER",
    "FORGET",
    "REMEMBER",
    "clicker",
    "confirmation_control",
    "confirmation_summary",
    "delete_answer",
    "delete_control",
    "delete_value",
    "memory_control",
    "memory_summary",
    "parse_payload",
    "payload_team",
    "read_delete_value",
    "respond",
]
