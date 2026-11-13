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

import contextvars
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from .blocks import MarkdownConverter, context_block, defuse_broadcasts, escape_mrkdwn, section_block
from .client import SlackClient
from .i18n import in_language, tr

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
#: The asker's *Answer in a form*, which opens the combined answer form (``forms.py``, ADR 0215).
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

DELETED = "Deleted."
ALREADY_GONE = "That answer is already gone."
NOT_THE_ASKER = "Only the person who asked can do that."
NOT_THE_ASKER_NAMED = "Only <@{user}> can do that — it's their request. You can start your own by mentioning me."
UNRECOGNISED = "I couldn't tell which answer that was."
CONFIRMATION_NEEDED = "This needs your confirmation before I go on:"
CONFIRMATION_EXPIRED = "This confirmation expired or was already answered — ask me again."
CONFIRMED = "Confirmed — running it now…"
DECLINED = "Cancelled — I won't do that."
CHOICE_PROMPT = "Pick an answer so I can go on."
DECLINE_PROMPT = "Slack can't collect this answer — you can decline it so I can go on."
ANSWERED = "Answered: {answer} — going on…"
CHOICE_EXPIRED = "This question expired or was already answered — ask me again."
FOLLOW_UP_PROMPT = "Ask next:"
FOLLOW_UP_EXPIRED = "Those suggestions expired or one was already picked — ask me directly."
ASKED = "<@{user}> asked: {text}"
MEMORY_WITHHELD = "Nothing from this was kept in memory:"
ANSWER_ELSEWHERE = "This needs an answer Slack can't collect here."
ANSWER_ELSEWHERE_LINKED = "This needs an answer Slack can't collect — answer it in <{url}|the project's web app>."
MEMORY_PROMPT = "Want me to remember this about you for next time?"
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
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Delete answer")},
                    "style": "danger",
                    "action_id": DELETE_ANSWER,
                    "value": value,
                    "confirm": {
                        "title": {"type": "plain_text", "text": tr("Delete this answer?")},
                        "text": {
                            "type": "mrkdwn",
                            "text": tr("This removes the answer from the channel for everyone."),
                        },
                        "confirm": {"type": "plain_text", "text": tr("Delete")},
                        "deny": {"type": "plain_text", "text": tr("Keep")},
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
        await _respond(client, response_url, tr(UNRECOGNISED))
        return
    channel, ts, asker = target
    if clicker(payload) != asker:
        await _respond(client, response_url, tr(NOT_THE_ASKER), replace_original=False)
        return
    try:
        await client.delete_message(channel=channel, ts=ts)
    except Exception as exc:
        logger.info("Slack: deleting answer %s in %s did nothing: %s", ts, channel, exc)
        await _respond(client, response_url, tr(ALREADY_GONE))
        return
    await _respond(client, response_url, tr(DELETED))


# --- tool confirmation ------------------------------------------------------------------------------


def confirmation_summary(interrupts: list[Any]) -> str:
    """What the turn stopped for, as plain text (a notification's fallback): one line per interrupt —
    its card's title (:func:`card_of`), else the tool and what the agent says it will do."""
    lines = []
    for interrupt in interrupts:
        card = card_of(interrupt)
        if card is not None:
            lines.append(f"• {card_title(card['title'], slack_ids(card))}")
            continue
        tool, message = _interrupt_parts(interrupt)
        message = escape_mrkdwn(message)
        lines.append(f"• *{escape_mrkdwn(tool)}* — {message}" if tool else f"• {message}")
    return tr(CONFIRMATION_NEEDED) + "\n" + "\n".join(lines)


#: The ``Interrupt.reason`` of a tool call waiting for approval (the ragbits adapter's, ADR 0005) —
#: the one kind of interrupt Confirm / Cancel answers.
TOOL_CALL_REASON = "tool_call"
#: Block Kit caps: one message's blocks (less the header and the note), a static select's options
#: and an option's text.
_MAX_INTERRUPT_SECTIONS = 40
_MAX_OPTIONS = 100
_MAX_OPTION_TEXT = 75
#: How many changes or people a card lists before saying how many more.
_MAX_CARD_LINES = 12
#: A Slack channel or user id, as a card names one in ``slack_ids``.
_SLACK_ID = re.compile(r"[CGUW][A-Z0-9]{8,}")


def card_of(interrupt: Any) -> dict[str, Any] | None:
    """The confirmation card an application put on an interrupt (ADR 0228): ``metadata["details"]``
    with at least a ``title`` — what happens, to what — and optionally ``where``, ``actor``,
    ``message`` (the text a message call sends), ``entry`` (what the call creates or removes:
    ``title``, ``lines``, ``people``), ``changes``, ``diff`` (``label``, ``before``, ``after``),
    ``more``, ``notice``, ``slack_ids`` (the channel and user ids its texts name, shown by name),
    ``confirm_label``, ``decline_label`` and ``destructive``. ``None`` without one."""
    metadata = getattr(interrupt, "metadata", None) or {}
    details = metadata.get("details") if isinstance(metadata, dict) else None
    if isinstance(details, dict) and isinstance(details.get("title"), str) and details["title"].strip():
        return details
    return None


def slack_ids(card: dict[str, Any] | None) -> list[str]:
    """The Slack ids a card says its texts name — never guessed from the text itself."""
    ids = (card or {}).get("slack_ids") or []
    return [str(i) for i in ids if isinstance(i, str) and _SLACK_ID.fullmatch(i)] if isinstance(ids, list) else []


def _named(text: str, ids: Sequence[str]) -> str:
    """``text`` (already escaped) with each of ``ids`` shown as the channel or person it is."""
    for slack_id in ids:
        mention = f"<#{slack_id}>" if slack_id[0] in "CG" else f"<@{slack_id}>"
        text = re.sub(rf"(?<![<#@\w]){slack_id}(?![\w>])", mention, text)
    return text


def card_title(title: str, ids: Sequence[str] = ()) -> str:
    """A card's title as mrkdwn: escaped, the Slack ids the card named shown by name."""
    return _named(escape_mrkdwn(title), ids)


def card_blocks(interrupt: Any) -> list[dict[str, Any]]:
    """One interrupt as the person reads it: its card — what, where, as whom, the message or entry
    it concerns, what changes, what else it sets off — or, without one, the tool and its line."""
    card = card_of(interrupt)
    if card is None:
        tool, message = _interrupt_parts(interrupt)
        message = escape_mrkdwn(message)
        return [section_block(f"*{escape_mrkdwn(tool)}* — {message}" if tool else message)]
    ids = slack_ids(card)
    blocks = [section_block(f"*{card_title(card['title'], ids)}*")]
    meta = [_named(escape_mrkdwn(str(card["where"])), ids)] if card.get("where") else []
    if card.get("actor"):
        meta.append(tr("as {actor}").format(actor=escape_mrkdwn(str(card["actor"]))))
    if meta:
        blocks.append(context_block(" · ".join(meta)))
    message = str(card.get("message") or "").strip()
    if message:
        quoted = MarkdownConverter.to_mrkdwn(defuse_broadcasts(message))
        blocks.append(section_block("\n".join("> " + line for line in quoted.splitlines())))
    entry = card.get("entry")
    if isinstance(entry, dict) and entry.get("title"):
        lines = [f"*{escape_mrkdwn(str(entry['title']))}*"]
        lines += [escape_mrkdwn(str(line)) for line in entry.get("lines") or [] if line]
        people = [escape_mrkdwn(str(person)) for person in entry.get("people") or []]
        if people:
            extra = len(people) - _MAX_CARD_LINES
            lines.append(", ".join(people[:_MAX_CARD_LINES]) + (f" +{extra}" if extra > 0 else ""))
        blocks.append(section_block("\n".join(lines)))
    lines = [f"• {escape_mrkdwn(str(change))}" for change in card.get("changes") or [] if change]
    for change in card.get("diff") or []:
        if isinstance(change, dict) and change.get("label"):
            before, after = (
                escape_mrkdwn(str(change.get("before") or "—")),
                escape_mrkdwn(str(change.get("after") or "—")),
            )
            lines.append(f"• *{escape_mrkdwn(str(change['label']))}*: ~{before}~ → {after}")
    listed_more = card.get("more")
    more = (listed_more if isinstance(listed_more, int) else 0) + max(0, len(lines) - _MAX_CARD_LINES)
    if lines:
        blocks.append(section_block("\n".join(lines[:_MAX_CARD_LINES]) + (f"\n+{more}" if more > 0 else "")))
    if card.get("notice"):
        blocks.append(context_block(escape_mrkdwn(str(card["notice"]))))
    return blocks


def confirmation_blocks(interrupts: list[Any], *, project_url: str | None = None) -> list[dict[str, Any]]:
    """What the turn stopped for, as Block Kit: each interrupt's card (:func:`card_blocks`), never its
    arguments, under a heading only when there is more than one or one has no card.

    An interrupt that is neither an approval nor a choice Slack can offer (:func:`choice_control`)
    is said to need answering elsewhere — with a link only when ``project_url`` is given, which the
    renderer does only in a person's own DM."""
    blocks: list[dict[str, Any]] = []
    if len(interrupts) > 1 or any(card_of(i) is None for i in interrupts):
        blocks.append(section_block(tr(CONFIRMATION_NEEDED)))
    for interrupt in interrupts[:_MAX_INTERRUPT_SECTIONS]:
        blocks.extend(card_blocks(interrupt))
    if any(not is_approval(i) and choices_of(i) is None for i in interrupts):
        note = tr(ANSWER_ELSEWHERE_LINKED).format(url=project_url) if project_url else tr(ANSWER_ELSEWHERE)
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


def confirmation_control(token: str, interrupts: Sequence[Any] = ()) -> list[dict[str, Any]]:
    """The asker's Confirm / Cancel pair — labelled as a single interrupt's card says ("Send message",
    "Don't send"), a danger button for one that cannot be undone; both values are the one token."""
    card = card_of(interrupts[0]) if len(interrupts) == 1 else None
    confirm = str((card or {}).get("confirm_label") or "") or tr("Confirm")
    decline = str((card or {}).get("decline_label") or "") or tr("Cancel")
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": confirm[:75]},
        "style": "danger" if (card or {}).get("destructive") else "primary",
        "action_id": CONFIRM_TOOL,
        "value": token,
    }
    cancel = {"type": "button", "text": {"type": "plain_text", "text": decline[:75]}, "action_id": CANCEL_TOOL}
    return [{"type": "actions", "elements": [button, {**cancel, "value": token}]}]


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
        section_block(f"{tr(CHOICE_PROMPT)}\n{escape_mrkdwn(message)}"),
        {
            "type": "actions",
            "elements": [
                {
                    "type": "static_select",
                    "action_id": ANSWER_CHOICE,
                    "placeholder": {"type": "plain_text", "text": tr("Choose…")},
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
        section_block(tr(DECLINE_PROMPT) + elsewhere),
        {"type": "actions", "elements": [_decline_button(token)]},
    ]


def _decline_button(token: str) -> dict[str, Any]:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": tr("Decline")},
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
    return [section_block(tr(FOLLOW_UP_PROMPT)), {"type": "actions", "elements": buttons}]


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
        {"type": "section", "text": {"type": "mrkdwn", "text": memory_summary(tr(MEMORY_PROMPT), contents)}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Remember this")},
                    "style": "primary",
                    "action_id": REMEMBER,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("No thanks")},
                    "action_id": FORGET,
                    "value": token,
                },
            ],
        },
    ]


async def respond(
    client: SlackClient,
    response_url: str,
    text: str,
    *,
    replace_original: bool = True,
    blocks: list[dict[str, Any]] | None = None,
) -> None:
    """Answer a click through its ``response_url`` — best-effort, never raising."""
    await _respond(client, response_url, text, replace_original=replace_original, blocks=blocks)


async def dismiss(client: SlackClient, response_url: str, *, keep: str = "") -> None:
    """Remove the message a click came from — its own outcome says the rest. Best-effort. With ``keep``
    (a :func:`delete_value`), the answer's *Delete answer* button it also carried stays (ADR 0228)."""
    if not response_url:
        return
    if keep:
        await _respond(client, response_url, tr("Delete answer"), blocks=delete_control(keep))
        return
    try:
        await client.respond(response_url, text="", delete_original=True)
    except Exception:
        logger.warning("Slack: removing an answered control failed", exc_info=True)


@dataclass(frozen=True)
class Click:
    """Where a click came from: the conversation, the person and the thread — what an answer to the
    click needs to stay where it belongs."""

    channel: str
    user: str
    thread_ts: str | None

    @classmethod
    def of(cls, payload: dict[str, Any]) -> Click | None:
        container = payload.get("container") or {}
        channel = container.get("channel_id") or (payload.get("channel") or {}).get("id")
        user = clicker(payload)
        thread = container.get("thread_ts") or (payload.get("message") or {}).get("thread_ts")
        if not channel or not user:
            return None
        return cls(str(channel), user, str(thread) if thread else None)


#: The click being answered (set by the channel per click). An answer through a ``response_url`` names
#: the clicked message's thread: without it Slack shows an ephemeral it replaces, or adds, in the
#: channel as well as in the thread (ADR 0228).
CURRENT_CLICK: contextvars.ContextVar[Click | None] = contextvars.ContextVar("ragbits_slack_click", default=None)


async def _respond(
    client: SlackClient,
    response_url: str,
    text: str,
    *,
    replace_original: bool = True,
    blocks: list[dict[str, Any]] | None = None,
) -> None:
    if not response_url:
        return
    click = CURRENT_CLICK.get()
    thread_ts = click.thread_ts if click is not None else None
    try:
        await client.respond(
            response_url, text=text, replace_original=replace_original, thread_ts=thread_ts, blocks=in_language(blocks)
        )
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
    "card_blocks",
    "card_of",
    "confirmation_blocks",
    "confirmation_control",
    "confirmation_summary",
    "is_approval",
    "read_choice",
    "delete_answer",
    "card_title",
    "delete_control",
    "delete_value",
    "memory_control",
    "memory_summary",
    "parse_payload",
    "payload_team",
    "read_delete_value",
    "respond",
]
