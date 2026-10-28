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

from .blocks import context_block, escape_mrkdwn, section_block
from .client import SlackClient

logger = logging.getLogger("serve")

#: The channel's own action ids — a listener may not register one of these.
DELETE_ANSWER = "ragbits_slack_delete_answer"
CONFIRM_TOOL = "ragbits_slack_confirm"
CANCEL_TOOL = "ragbits_slack_cancel"
REMEMBER = "ragbits_slack_remember"
FORGET = "ragbits_slack_no_thanks"
#: The asker's pick from an interrupt's choices (:func:`choice_control`), and their refusal to
#: answer one at all — the only answer an interrupt Slack cannot collect is offered (:func:`decline_control`).
ANSWER_CHOICE = "ragbits_slack_answer"
DECLINE_ANSWER = "ragbits_slack_decline"
#: A suggested next question the asker picked (:func:`followup_control`).
FOLLOW_UP = "ragbits_slack_follow_up"
#: The asker's *Answer in a form*, which opens the combined answer form (``forms.py``, ADR 0212).
OPEN_FORM = "ragbits_slack_open_form"
BUILTIN_ACTIONS = frozenset(
    {
        DELETE_ANSWER,
        CONFIRM_TOOL,
        CANCEL_TOOL,
        REMEMBER,
        FORGET,
        ANSWER_CHOICE,
        DECLINE_ANSWER,
        FOLLOW_UP,
        OPEN_FORM,
        # Ask an operator (ADR 0213) and the private follow-up (ADR 0214), spelled where they are defined.
        "ragbits_slack_ask_operator",
        "ragbits_slack_home_link",
        "ragbits_slack_ask_privately",
        "ragbits_slack_not_privately",
        "ragbits_slack_share_private",
        "ragbits_slack_keep_private",
    }
)

#: The ``kind`` of a pending row behind a Confirm / Cancel pair, and behind Remember / No thanks.
CONFIRM = "confirm"
MEMORY = "memory"
#: The ``kind`` behind a pick-list or a decline (an interrupt that is not a plain approval), and
#: behind a follow-up question.
CHOICE = "choice"
FOLLOW_UPS = "follow_ups"

DELETE_PROMPT = "Only you can see this. Delete my answer above if it shouldn't stay in the channel."
DELETED = "Deleted."
ALREADY_GONE = "That answer is already gone."
NOT_THE_ASKER = "Only the person who asked can do that."
NOT_THE_ASKER_NAMED = "Only <@{user}> can do that — it's their request. You can start your own by mentioning me."
UNRECOGNISED = "I couldn't tell which answer that was."
CONFIRMATION_NEEDED = "This needs your confirmation before I go on:"
CONFIRM_PROMPT = "Only you can see this. Confirm so I can run it, or cancel."
CONFIRMATION_EXPIRED = "This confirmation expired or was already answered — ask me again."
CONFIRMED = "Confirmed — running it now…"
DECLINED = "Cancelled — I won't do that."
CHOICE_PROMPT = "Only you can see this. Pick an answer so I can go on."
DECLINE_PROMPT = "Only you can see this. Slack can't collect this answer — you can decline it so I can go on."
ANSWERED = "Answered: {answer} — going on…"
CHOICE_EXPIRED = "This question expired or was already answered — ask me again."
FOLLOW_UP_PROMPT = "Only you can see this. Ask next:"
FOLLOW_UP_EXPIRED = "Those suggestions expired or one was already picked — ask me directly."
ASKED = "<@{user}> asked: {text}"
MEMORY_WITHHELD = "Only you can see this. Nothing from this was kept in memory:"
ANSWER_ELSEWHERE = "This needs an answer Slack can't collect here."
ANSWER_ELSEWHERE_LINKED = "This needs an answer Slack can't collect — answer it in <{url}|the project's web app>."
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
        tool, message = _interrupt_parts(interrupt)
        message = escape_mrkdwn(message)
        lines.append(f"• *{escape_mrkdwn(tool)}* — {message}" if tool else f"• {message}")
    return CONFIRMATION_NEEDED + "\n" + "\n".join(lines)


#: The ``Interrupt.reason`` of a tool call waiting for approval (the ragbits adapter's, ADR 0005) —
#: the one kind of interrupt Confirm / Cancel answers.
TOOL_CALL_REASON = "tool_call"
#: Block Kit caps: one message's blocks (less the header and the note), a static select's options
#: and an option's text.
_MAX_INTERRUPT_SECTIONS = 40
_MAX_OPTIONS = 100
_MAX_OPTION_TEXT = 75


def confirmation_blocks(interrupts: list[Any], *, project_url: str | None = None) -> list[dict[str, Any]]:
    """:func:`confirmation_summary` as Block Kit, for the thread: one section per interrupt — the
    tool and what the agent says it will do, escaped, never its arguments (``metadata.arguments``
    is the tool's input, which the thread does not need to see).

    An interrupt that is neither an approval nor a choice Slack can offer (:func:`choice_control`)
    is said to need answering elsewhere — with a link only when ``project_url`` is given, which the
    renderer does only in a person's own DM."""
    blocks = [section_block(CONFIRMATION_NEEDED)]
    for interrupt in interrupts[:_MAX_INTERRUPT_SECTIONS]:
        tool, message = _interrupt_parts(interrupt)
        message = escape_mrkdwn(message)
        blocks.append(section_block(f"*{escape_mrkdwn(tool)}* — {message}" if tool else message))
    if any(not is_approval(i) and choices_of(i) is None for i in interrupts):
        note = ANSWER_ELSEWHERE_LINKED.format(url=project_url) if project_url else ANSWER_ELSEWHERE
        blocks.append(context_block(note))
    return blocks


def is_approval(interrupt: Any) -> bool:
    """Whether Confirm / Cancel answers ``interrupt``: a tool call waiting for approval, or an
    interrupt that asks for no particular answer (no ``response_schema``)."""
    reason = getattr(interrupt, "reason", None)
    return reason == TOOL_CALL_REASON or getattr(interrupt, "response_schema", None) is None


def _interrupt_parts(interrupt: Any) -> tuple[str | None, str]:
    metadata = getattr(interrupt, "metadata", None) or {}
    tool = metadata.get("tool_name") if isinstance(metadata, dict) else None
    message = getattr(interrupt, "message", None) or getattr(interrupt, "reason", None) or "an action"
    return (str(tool) if tool else None), str(message)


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


# --- a choice an interrupt asks for --------------------------------------------------------------


def choices_of(interrupt: Any) -> tuple[str | None, list[Any]] | None:
    """What an interrupt's ``response_schema`` lets a person pick from — ``(field, values)`` — or
    ``None`` when it asks for anything Slack cannot offer as a pick-list.

    Three JSON Schema shapes are a choice: an ``enum`` (``{"enum": [...]}``), a ``boolean``, and an
    object of exactly one such property (``field`` names it; ``None`` for the bare forms). Anything
    else — free text, several fields, nested objects — is answered in the web app instead."""
    schema = getattr(interrupt, "response_schema", None)
    if not isinstance(schema, dict):
        return None
    bare = _schema_choices(schema)
    if bare is not None:
        return None, bare
    properties = schema.get("properties")
    if schema.get("type") == "object" and isinstance(properties, dict) and len(properties) == 1:
        ((field, inner),) = properties.items()
        values = _schema_choices(inner) if isinstance(inner, dict) else None
        if values is not None:
            return str(field), values
    return None


def _schema_choices(schema: dict[str, Any]) -> list[Any] | None:
    enum = schema.get("enum")
    if isinstance(enum, list) and 0 < len(enum) <= _MAX_OPTIONS and all(_is_scalar(v) for v in enum):
        return list(enum)
    if schema.get("type") == "boolean":
        return [True, False]
    return None


def _is_scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) and not (isinstance(value, str) and not value)


def choice_control(token: str, interrupt: Any) -> list[dict[str, Any]] | None:
    """The asker's pick-list for an interrupt that asks for a choice (:func:`choices_of`), or
    ``None`` when it does not. Each option's value is ``<token>:<index>`` — the index into the
    schema, never the value itself — so a click is read back against the schema kept with the
    token (:func:`read_choice`), and an edited value names nothing."""
    choices = choices_of(interrupt)
    if choices is None:
        return None
    _field, values = choices
    _tool, message = _interrupt_parts(interrupt)
    options = [
        {
            "text": {"type": "plain_text", "text": _option_text(value)},
            "value": f"{token}:{index}",
        }
        for index, value in enumerate(values)
    ]
    return [
        section_block(f"{CHOICE_PROMPT}\n{escape_mrkdwn(message)}"),
        {
            "type": "actions",
            "elements": [
                {
                    "type": "static_select",
                    "action_id": ANSWER_CHOICE,
                    "placeholder": {"type": "plain_text", "text": "Choose…"},
                    "options": options,
                },
                _decline_button(token),
            ],
        },
    ]


def decline_control(token: str, *, project_url: str | None = None) -> list[dict[str, Any]]:
    """The asker's way out of an interrupt Slack cannot collect an answer for — a schema it cannot
    offer as a pick-list, or several questions at once: decline it (the agent hears a cancelled
    answer and goes on), or — in a person's own DM, with ``project_url`` — answer it in the web app."""
    elsewhere = f" Or answer it in <{project_url}|the project's web app>." if project_url else ""
    return [
        section_block(DECLINE_PROMPT + elsewhere),
        {"type": "actions", "elements": [_decline_button(token)]},
    ]


def _decline_button(token: str) -> dict[str, Any]:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": "Decline"},
        "action_id": DECLINE_ANSWER,
        "value": token,
    }


def answer_text(value: Any) -> str:
    """How an answer reads back to the person — ``{"seat": "aisle"}`` as ``aisle``."""
    if isinstance(value, dict) and len(value) == 1:
        (value,) = value.values()
    return _option_text(value)


def _option_text(value: Any) -> str:
    if isinstance(value, bool):
        text = "Yes" if value else "No"
    else:
        text = str(value)
    return text if len(text) <= _MAX_OPTION_TEXT else text[: _MAX_OPTION_TEXT - 1] + "…"


def choice_token(action: dict[str, Any]) -> str | None:
    """The pending token a pick-list click carries — what the click claims, before it is read."""
    selected = action.get("selected_option") or {}
    value = str(selected.get("value") or "") if isinstance(selected, dict) else ""
    token, sep, _index = value.rpartition(":")
    return token if sep and token else None


def read_choice(response_schema: Any, action: dict[str, Any]) -> Any | None:
    """The resume payload a pick-list click answers with — ``{field: value}``, or the bare value —
    read against the ``response_schema`` the interrupt carried (kept with its token), or ``None``
    when the click names no option of it."""
    choices = choices_of(_SchemaOnly(response_schema))
    selected = action.get("selected_option") or {}
    value = str(selected.get("value") or "") if isinstance(selected, dict) else ""
    _token, sep, index = value.rpartition(":")
    if choices is None or not sep or not index.isdigit():
        return None
    field, values = choices
    if int(index) >= len(values):
        return None
    picked = values[int(index)]
    return {field: picked} if field is not None else picked


class _SchemaOnly:
    def __init__(self, response_schema: Any) -> None:
        self.response_schema = response_schema


# --- follow-up questions ------------------------------------------------------------------------------

#: Slack's caps on what a follow-up button carries: five buttons is a row a person reads at a glance.
MAX_FOLLOW_UPS = 5
_MAX_BUTTON_TEXT = 75


def followup_control(token: str, questions: list[str]) -> list[dict[str, Any]]:
    """The asker's suggested next questions (``ragbits.followup_messages``) as buttons. Each value is
    ``<token>:<index>`` — the question itself stays in the store, so a click asks only what was
    offered, once."""
    buttons = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": _clip_text(question, _MAX_BUTTON_TEXT)},
            "action_id": f"{FOLLOW_UP}_{index}",
            "value": f"{token}:{index}",
        }
        for index, question in enumerate(questions[:MAX_FOLLOW_UPS])
    ]
    return [section_block(FOLLOW_UP_PROMPT), {"type": "actions", "elements": buttons}]


def is_follow_up(action_id: str) -> bool:
    """Whether ``action_id`` is one of :func:`followup_control`'s buttons (Slack needs each
    ``action_id`` in a block to be unique, so they are numbered)."""
    prefix, _sep, index = action_id.rpartition("_")
    return prefix == FOLLOW_UP and index.isdigit()


def picked(action: dict[str, Any]) -> tuple[str, int] | None:
    """``(token, index)`` from a follow-up click's value, or ``None`` when it is not one."""
    token, sep, index = str(action.get("value") or "").rpartition(":")
    return (token, int(index)) if sep and token and index.isdigit() else None


def _clip_text(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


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
    "ANSWER_CHOICE",
    "BUILTIN_ACTIONS",
    "DECLINE_ANSWER",
    "FOLLOW_UP",
    "answer_text",
    "decline_control",
    "followup_control",
    "is_follow_up",
    "picked",
    "CANCEL_TOOL",
    "CONFIRM_TOOL",
    "DELETE_ANSWER",
    "FORGET",
    "REMEMBER",
    "choice_control",
    "choice_token",
    "choices_of",
    "clicker",
    "confirmation_blocks",
    "confirmation_control",
    "confirmation_summary",
    "is_approval",
    "read_choice",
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
