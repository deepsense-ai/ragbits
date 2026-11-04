"""The combined answer form: several questions a turn stopped on, answered together in one Slack
modal (ADR 0212, ADR 0215, issue #426).

A turn whose interrupts each carry a ``response_schema`` Slack can collect — an object of plain
fields, or a bare enum or boolean — is offered *Answer in a form* beside Decline, to the asker alone.
The click opens a modal (``views.open``, within the three seconds its ``trigger_id`` lives); its
``private_metadata`` is the opaque token of the pending row and nothing else — every question, every
schema and every answer stays server-side. The submission (``view_submission``) is answered in the
HTTP acknowledgement itself: values are read back against the schemas kept with the token and any
error goes back keyed by the input's ``block_id``, so Slack shows it on the field; only a valid one
claims the row — once, by its asker, before it expires, from the very view it was opened as — and the
turn resumes after the acknowledgement, never before it.

Supported field shapes, each only when Slack can collect it exactly:

- ``string`` — a plain text input (``maxLength`` ≤ 3000, ``minLength``); ``format: "date"`` a date
  picker; ``enum`` of strings a static select;
- ``integer`` / ``number`` — a number input with its ``minimum`` / ``maximum``;
- ``boolean`` — Yes / No radio buttons (explicit, so an unanswered required one is an error, never a
  silent ``false``);
- ``array`` of string ``enum`` items — a multi-select with ``minItems`` / ``maxItems``.

Anything else — nested objects, ``oneOf``, patterns, a schema too large for one modal — is not a
form; the turn falls back to Decline (and, in a person's own DM, the web app), as before.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from .i18n import tr
from .interactions import DECLINE_ANSWER, OPEN_FORM

#: The modal's ``callback_id``: what routes a ``view_submission`` here.
FORM_CALLBACK = "ragbits_slack_answer_form"
#: The one ``action_id`` every input carries; the ``block_id`` names the field.
FIELD_ACTION = "answer"

#: Slack's own caps: blocks in a modal, a select's options, a text input, a title.
MAX_BLOCKS = 100
MAX_OPTIONS = 100
MAX_TEXT = 3000
_OPTION_TEXT = 75
_LABEL = 2000
_TITLE = "Answer"

FORM_PROMPT = "I need a few answers at once — answer them together in a form, or decline."
FORM_EXPIRED = "This form expired or was already answered — ask me again."
FORM_ANSWERED = "Answered in the form — going on…"


@dataclass(frozen=True)
class Field:
    """One input of the form: where it is (``question`` — the interrupt's index; ``name`` — the
    property, ``None`` for a bare schema), what it is, and the schema it is read against."""

    question: int
    name: str | None
    label: str
    kind: str  # "text" | "date" | "select" | "number" | "boolean" | "multi"
    required: bool
    schema: dict

    @property
    def block_id(self) -> str:
        # By position, never by the property's own name — that is the agent's, of any length or shape.
        return f"q{self.question}f{self._index}"

    _index: int = 0


def form_fields(schemas: list[Any]) -> list[Field] | None:
    """The form's fields for one schema per question, in order — or ``None`` when any schema is
    not one Slack can collect exactly, or the whole would not fit one modal."""
    fields: list[Field] = []
    for question, schema in enumerate(schemas):
        one = _question_fields(question, schema)
        if one is None:
            return None
        fields.extend(one)
    # A header per question, and the inputs: within Slack's block cap, with room to spare.
    if not fields or len(fields) + len(schemas) > MAX_BLOCKS:
        return None
    return fields


#: The only keywords a form understands, by shape. Anything else in a schema — ``multipleOf``,
#: ``exclusiveMinimum``, ``const``, ``if``, ``dependencies``, ``pattern``, ``oneOf`` … — would be a
#: constraint the form could not enforce, so the schema is not a form at all: it is never weakened.
_DOC = {"title", "description", "default", "examples"}
_OBJECT_KEYS = _DOC | {"type", "properties", "required", "additionalProperties", "$schema"}
_KEYS = {
    "text": _DOC | {"type", "minLength", "maxLength"},
    "date": _DOC | {"type", "format"},
    "select": _DOC | {"type", "enum"},
    "number": _DOC | {"type", "minimum", "maximum"},
    "boolean": _DOC | {"type"},
    "multi": _DOC | {"type", "items", "minItems", "maxItems", "uniqueItems"},
}


def _question_fields(question: int, schema: Any) -> list[Field] | None:
    if not isinstance(schema, dict):
        return None
    if schema.get("type") == "object" or "properties" in schema:
        if set(schema) - _OBJECT_KEYS or schema.get("type") not in (None, "object"):
            return None
        if schema.get("additionalProperties", False) not in (False, True):
            return None
        properties = schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            return None
        required = schema.get("required", [])
        if (
            not isinstance(required, list)
            or not all(isinstance(name, str) and name in properties for name in required)
            or len(set(required)) != len(required)
        ):
            return None
        fields = []
        for index, (name, inner) in enumerate(properties.items()):
            kind = _kind(inner)
            if kind is None:
                return None
            fields.append(Field(question, str(name), _label(inner, str(name)), kind, name in required, inner, index))
        return fields
    kind = _kind(schema)
    if kind not in ("select", "boolean"):
        return None
    return [Field(question, None, _label(schema, "Answer"), kind, True, schema, 0)]


def _label(schema: dict, fallback: str) -> str:
    for candidate in (schema.get("title"), schema.get("description"), fallback):
        if isinstance(candidate, str) and _clip(candidate, _LABEL):
            return _clip(candidate, _LABEL)
    return "Answer"


def _count(value: Any, *, minimum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _kind(schema: Any) -> str | None:  # noqa: PLR0911, PLR0912 — one branch per shape a form can take
    """Which input collects a property exactly — every keyword it carries understood and every bound
    consistent — or ``None``."""
    if not isinstance(schema, dict):
        return None
    kind = schema.get("type")
    if "enum" in schema:
        enum = schema["enum"]
        if (
            kind not in (None, "string")
            or not isinstance(enum, list)
            or not 0 < len(enum) <= MAX_OPTIONS
            or not all(isinstance(value, str) and _clip(value, _OPTION_TEXT) for value in enum)
            or len(set(enum)) != len(enum)
        ):
            return None
        shape = "select"
    elif kind == "string" and schema.get("format") == "date":
        shape = "date"
    elif kind == "string":
        if "format" in schema:
            return None
        low, high = schema.get("minLength", 0), schema.get("maxLength", MAX_TEXT)
        if not (_count(low, minimum=0) and _count(high, minimum=1) and high <= MAX_TEXT and low <= high):
            return None
        shape = "text"
    elif kind in ("integer", "number"):
        low, high = schema.get("minimum"), schema.get("maximum")
        if any(bound is not None and not _finite(bound) for bound in (low, high)):
            return None
        if low is not None and high is not None and low > high:
            return None
        shape = "number"
    elif kind == "boolean":
        shape = "boolean"
    elif kind == "array":
        items = schema.get("items")
        low, high = schema.get("minItems", 0), schema.get("maxItems", MAX_OPTIONS)
        if _kind(items) != "select" or schema.get("uniqueItems", True) is not True:
            return None
        if not (_count(low, minimum=0) and _count(high, minimum=1) and low <= high):
            return None
        shape = "multi"
    else:
        return None
    return shape if not set(schema) - _KEYS[shape] else None


# --- the modal ----------------------------------------------------------------------------------------


def form_view(token: str, questions: list[str], fields: list[Field]) -> dict:
    """The modal: one header per question (its message, as the agent wrote it), then its inputs.
    ``private_metadata`` is the token alone."""
    blocks: list[dict] = []
    for question, text in enumerate(questions):
        blocks.append({"type": "header", "text": {"type": "plain_text", "text": _clip(text or "Question", 150)}})
        blocks.extend(_input(field) for field in fields if field.question == question)
    return {
        "type": "modal",
        "callback_id": FORM_CALLBACK,
        "private_metadata": token,
        "notify_on_close": False,
        "title": {"type": "plain_text", "text": _TITLE},
        "submit": {"type": "plain_text", "text": tr("Submit")},
        "close": {"type": "plain_text", "text": tr("Cancel")},
        "blocks": blocks,
    }


def _input(field: Field) -> dict:
    schema = field.schema
    element: dict[str, Any]
    if field.kind == "text":
        element = {
            "type": "plain_text_input",
            "action_id": FIELD_ACTION,
            "max_length": int(schema.get("maxLength", MAX_TEXT)),
        }
        if isinstance(schema.get("minLength"), int) and schema["minLength"] > 0:
            element["min_length"] = min(int(schema["minLength"]), MAX_TEXT)
        if schema.get("maxLength", MAX_TEXT) > 150:
            element["multiline"] = True
    elif field.kind == "date":
        element = {"type": "datepicker", "action_id": FIELD_ACTION}
    elif field.kind == "select":
        element = {"type": "static_select", "action_id": FIELD_ACTION, "options": _options(schema["enum"])}
    elif field.kind == "multi":
        element = {
            "type": "multi_static_select",
            "action_id": FIELD_ACTION,
            "options": _options(schema["items"]["enum"]),
        }
        if "maxItems" in schema:
            element["max_selected_items"] = schema["maxItems"]
    elif field.kind == "number":
        element = {
            "type": "number_input",
            "action_id": FIELD_ACTION,
            "is_decimal_allowed": schema.get("type") == "number",
        }
        for key, slack_key in (("minimum", "min_value"), ("maximum", "max_value")):
            if schema.get(key) is not None:
                element[slack_key] = str(schema[key])
    else:  # boolean
        element = {
            "type": "radio_buttons",
            "action_id": FIELD_ACTION,
            "options": [
                {"text": {"type": "plain_text", "text": tr("Yes")}, "value": "true"},
                {"text": {"type": "plain_text", "text": tr("No")}, "value": "false"},
            ],
        }
    block = {
        "type": "input",
        "block_id": field.block_id,
        "label": {"type": "plain_text", "text": _clip(field.label, _LABEL)},
        "element": element,
        "optional": not field.required,
    }
    if isinstance(schema.get("description"), str) and schema.get("title"):
        block["hint"] = {"type": "plain_text", "text": _clip(schema["description"], _LABEL)}
    return block


def _options(values: list[str]) -> list[dict]:
    # Each option's value is its index, read back against the schema — never the value itself.
    return [
        {"text": {"type": "plain_text", "text": _clip(value, _OPTION_TEXT)}, "value": str(i)}
        for i, value in enumerate(values)
    ]


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --- the submission -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Read:
    """A submission read back: one payload per question, or the errors to show, by ``block_id``."""

    answers: list[Any]
    errors: dict[str, str]


def read_submission(fields: list[Field], questions: int, state: Any) -> Read:
    """``view.state.values`` read against the fields — each value parsed, checked against its schema,
    an error per field Slack can show beside it. Nothing the schema does not declare is read; a block
    that is missing or not the shape its input answers with is an error, never an empty answer."""
    values = state.get("values") if isinstance(state, dict) else None
    values = values if isinstance(values, dict) else {}
    answers: list[Any] = [{} for _ in range(questions)]
    errors: dict[str, str] = {}
    for field in fields:
        block = values.get(field.block_id)
        raw = block.get(FIELD_ACTION) if isinstance(block, dict) else None
        if not isinstance(raw, dict):
            errors[field.block_id] = "Answer this one again."
            continue
        try:
            value = _parse(field, raw)
        except ValueError as refused:
            errors[field.block_id] = str(refused)
            continue
        if value is _ABSENT:
            if field.required:
                errors[field.block_id] = "This one is required."
            continue
        if field.name is None:
            answers[field.question] = value
        else:
            answers[field.question][field.name] = value
    return Read(answers, errors)


#: An input left empty: absent from the answer, which ``required`` decides about.
_ABSENT = object()


def _parse(field: Field, raw: dict) -> Any:  # noqa: PLR0911, PLR0912 — one branch per input kind
    schema = field.schema
    if field.kind == "text":
        text = raw.get("value")
        if text is None or text == "":
            return _ABSENT
        if not isinstance(text, str):
            raise ValueError("Write this as text.")
        if len(text) < schema.get("minLength", 0):
            raise ValueError(f"At least {schema['minLength']} characters.")
        if len(text) > schema.get("maxLength", MAX_TEXT):
            raise ValueError(f"At most {schema.get('maxLength', MAX_TEXT)} characters.")
        return text
    if field.kind == "date":
        picked = raw.get("selected_date")
        if picked is None or picked == "":
            return _ABSENT
        if not isinstance(picked, str) or not _DATE.fullmatch(picked):
            raise ValueError("Pick a date.")
        try:
            date.fromisoformat(picked)
        except ValueError:
            raise ValueError("Pick a date.") from None
        return picked
    if field.kind == "select":
        option = raw.get("selected_option")
        if option is None:
            return _ABSENT
        return _picked(schema["enum"], option)
    if field.kind == "multi":
        options = raw.get("selected_options")
        if options is None or options == []:
            return _ABSENT
        if not isinstance(options, list):
            raise ValueError("Pick from the options.")
        picked = [_picked(schema["items"]["enum"], option) for option in options]
        if len(set(picked)) != len(picked):
            raise ValueError("Pick each one once.")
        if len(picked) < schema.get("minItems", 0):
            raise ValueError(f"Pick at least {schema['minItems']}.")
        if len(picked) > schema.get("maxItems", MAX_OPTIONS):
            raise ValueError(f"Pick at most {schema['maxItems']}.")
        return picked
    if field.kind == "number":
        text = raw.get("value")
        if text is None or text == "":
            return _ABSENT
        if not isinstance(text, str) or len(text) > _NUMBER_CHARS or not _NUMBER.fullmatch(text):
            raise ValueError("Write a number.")
        if schema.get("type") == "integer" and not _INTEGER.fullmatch(text):
            raise ValueError("Write a whole number.")
        number: int | float = int(text) if schema.get("type") == "integer" else float(text)
        if not math.isfinite(number):
            raise ValueError("Write a smaller number.")
        if schema.get("minimum") is not None and number < schema["minimum"]:
            raise ValueError(f"At least {schema['minimum']}.")
        if schema.get("maximum") is not None and number > schema["maximum"]:
            raise ValueError(f"At most {schema['maximum']}.")
        return number
    option = raw.get("selected_option")
    if option is None:
        return _ABSENT
    value = option.get("value") if isinstance(option, dict) else None
    if value not in ("true", "false"):
        raise ValueError("Pick Yes or No.")
    return value == "true"


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NUMBER_CHARS = 40
_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_INTEGER = re.compile(r"-?\d+")


def _picked(values: list[str], option: Any) -> str:
    index = option.get("value") if isinstance(option, dict) else None
    if not isinstance(index, str) or not index.isdigit() or int(index) >= len(values):
        raise ValueError("Pick one of the options.")
    return values[int(index)]


def answer_form_control(token: str) -> list[dict]:
    """The asker's *Answer in a form* and Decline, both naming the one token."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": tr(FORM_PROMPT)}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Answer in a form")},
                    "style": "primary",
                    "action_id": OPEN_FORM,
                    "value": token,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr("Decline")},
                    "action_id": DECLINE_ANSWER,
                    "value": token,
                },
            ],
        },
    ]


__all__ = [
    "FIELD_ACTION",
    "FORM_CALLBACK",
    "OPEN_FORM",
    "Field",
    "Read",
    "answer_form_control",
    "form_fields",
    "form_view",
    "read_submission",
]
