"""Deterministic annotation fixtures: dimensions, a multi-label conversation script, and configured
documents for reload and switched-off behaviour.

No model, no key, no network: every classifier here is a keyword rule over the latest user message,
so the stored labels — and the native ``annotations`` facts built from them — are fixed by the script.
Shared by the tests that need a labelled conversation without caring how it was labelled.

The script is built so one conversation exercises every role the facts know:

=========  ========================================  ===================================================
turn       user message                              ``topic`` after the turn
=========  ========================================  ===================================================
0          "I need a refund"                         main ``refund``
1          "billing and account — quote me exactly"  main ``billing``, additional ``account``;
                                                     ``refund`` is now ``seen_only`` (sticky, undated)
=========  ========================================  ===================================================

Turn 1 also makes the classifier return a free-text quote, which is outside the closed set and must
never be stored. ``language`` is a single-label ``before`` dimension, so it rides the turn
transaction; ``broken`` raises on every turn, so a turn that classifies with it must still persist.
"""

from __future__ import annotations

from rb2.annotations import Annotator, TurnText, single_label

TOPIC_LABELS = ("billing", "account", "refund", "other")
LANGUAGE_LABELS = ("en", "pl", "other")

#: Keyword → label, in the order a message names them. The order is the rank: the first keyword the
#: message contains becomes ``main``.
_TOPIC_KEYWORDS = (("refund", "refund"), ("billing", "billing"), ("invoice", "billing"), ("account", "account"))

CONVERSATION = "c-multi"

#: (conversation id, user message), in order.
SCRIPT: tuple[tuple[str, str], ...] = (
    (CONVERSATION, "I need a refund"),
    (CONVERSATION, "billing and account — quote me exactly"),
)

#: What the native facts carry for :data:`CONVERSATION` once :data:`SCRIPT` ran:
#: ``(dimension, label) -> (role, time_exact)``.
EXPECTED_FACTS: dict[tuple[str, str], tuple[str, int]] = {
    ("topic", "billing"): ("main", 1),
    ("topic", "account"): ("additional", 1),
    ("topic", "refund"): ("seen_only", 0),
    ("language", "en"): ("main", 1),
}


def classify_topic(text: TurnText) -> list[str]:
    """Every topic the latest message names, first-named first — plus a free-text quote when asked
    to "quote", which the closed-set check must drop."""
    message = (text.user_text or "").lower()
    first: dict[str, int] = {}
    for word, label in _TOPIC_KEYWORDS:
        if word in message:
            first[label] = min(first.get(label, len(message)), message.index(word))
    labels = sorted(first, key=first.__getitem__) or ["other"]
    if "quote" in message:
        labels.append(f"user said: {text.user_text}")
    return labels


def classify_language(text: TurnText) -> str:
    message = (text.user_text or "").lower()
    return "pl" if any(word in message for word in ("dzień", "proszę", "faktura")) else "en"


def broken(_text: TurnText) -> str:
    raise RuntimeError("classifier down")


def declared(*, with_broken: bool = False) -> dict[str, Annotator]:
    """The dimensions an app declares in code for the script."""
    dimensions = {
        "topic": Annotator(labels=TOPIC_LABELS, classify=classify_topic, version="3"),
        "language": Annotator(labels=LANGUAGE_LABELS, classify=classify_language, render=single_label, phase="before"),
    }
    if with_broken:
        dimensions["broken"] = Annotator(labels=("a", "b"), classify=broken)
    return dimensions


def outcome_spec(*, enabled: bool = True, version: str = "1", name: str = "outcome") -> dict:
    """A configured dimension as the launcher serves it (``AnnotationsDocument.dimensions[*]``)."""
    return {
        "name": name,
        "display_name": "Outcome",
        "labels": ["resolved", "unresolved", "escalated"],
        "prompt": "Judge whether the conversation reached what the user wanted.",
        "phase": "after",
        "multi_label": False,
        "input": "conversation",
        "version": version,
        "enabled": enabled,
    }


def document(revision: int, *dimensions: dict) -> dict:
    """A configured document, as the poller reads it from the launcher."""
    return {
        "revision": revision,
        "updated_at": f"2026-11-0{revision}T00:00:00Z",
        "updated_by": "ada",
        "dimensions": list(dimensions),
    }
