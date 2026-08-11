"""Serve the conversation classifiers through the ragbits AG-UI server, with write-time annotations.

End-to-end demo of the write-time annotation seam plus the **turn epilogue**, over three dimensions
and the whole conversation:

1. ``@app.agent`` just streams a short, friendly acknowledgement — it does no classification itself.
2. ``app.use(annotations(topic=..., language=..., sensitive=...)`` registers three ``phase="after"``
   write-time ``Annotator``s. After each turn commits, the server classifies the *whole*
   conversation's user text and stores the labels under ``metadata.annotations.<name>`` — ``topic``
   keeps a full ``labels`` list, all three accumulate a sticky ``seen`` set (see
   ``rb2.annotations``).
3. ``app.set_epilogue(annotations_card, topic_shift_notice, classify_inline=True)`` surfaces that
   *same* after-phase result as follow-up events rendered below the reply — a ``rb2.annotations``
   card of the labels, and, when the conversation's main topic has shifted from earlier turns, a
   "start a fresh conversation" suggestion. Both producers read this turn's labels, so
   ``classify_inline=True`` runs the classification inline; it runs **once** per turn and both stores
   and renders it — no cache, no double call.

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/classification/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=...`` + that provider's key).

Or just run ``mise r examples:classification`` to start both at once.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import rb2
from ag_ui.core import BaseEvent

# Runnable as a script: examples/classification/ is sys.path[0], so `agent` imports as a sibling.
from agent import (
    INTENT_LABELS,
    LANGUAGE_LABELS,
    NON_TOPIC_LABELS,
    SENSITIVE_LABELS,
    classify_language,
    classify_sensitive,
    classify_topics,
    language_labels,
    responder_agent,
    topic_labels,
)
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.serve import Epilogue, annotations_card, text_message
from rb2.annotations import Annotator, TurnText, single_label
from rb2.annotations.serve import annotations

app = rb2.create_app()


@app.agent(name="classifier")
async def classifier(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent | BaseEvent]:
    """Stream a brief acknowledgement. The turn's classification labels are not produced here — the
    write-time annotators classify after the turn commits, and the epilogue renders them as a card."""
    async with responder_agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event


# The three classifiers, wired as write-time annotation dimensions (default `phase="after"`, so they
# run post-commit). Each is an async classifier over the whole-conversation transcript
# (`turn.conversation`), falling back to the latest turn's user text; awaited on the loop by the
# annotation seam, so a client disconnect aborts an in-flight classify mid-flight.
async def _classify_topic(turn: TurnText) -> list[str]:
    return topic_labels(await classify_topics(turn.conversation or turn.user_text or ""))


async def _classify_language(turn: TurnText) -> list[str]:
    return language_labels(await classify_language(turn.conversation or turn.user_text or ""))


async def _classify_sensitive(turn: TurnText) -> str:
    return await classify_sensitive(turn.conversation or turn.user_text or "")


app.use(
    annotations(
        # topic/language are ranked multi-label: they keep the default `ranked_labels` render, which
        # stores `main` (element 0) + `additional`. `sensitive` is single-label, so it renders with
        # `single_label` — just `main`, no always-empty `additional`.
        topic=Annotator(labels=INTENT_LABELS, classify=_classify_topic, version="v1"),
        language=Annotator(labels=LANGUAGE_LABELS, classify=_classify_language, version="v1"),
        sensitive=Annotator(labels=SENSITIVE_LABELS, classify=_classify_sensitive, render=single_label, version="v1"),
    )
)


async def topic_shift_notice(epilogue: Epilogue) -> list[BaseEvent]:
    """Epilogue producer: when the conversation's dominant topic has shifted from what earlier turns
    established, suggest starting a fresh thread — emitted deterministically, so it never fires on the
    first turn or on a mere change of phrasing.

    Compares this turn's stored primary topic (``epilogue.annotations``) to the one stored *before*
    this turn (``epilogue.previous_annotations``), skipping the non-topic labels. Because it reads the
    *whole-conversation* main topic, detection is sticky: on a long thread the accumulated history
    dilutes a latest-turn switch, so this may not fire — an accepted trade-off of whole-conversation
    classification (it's what keeps the stored label stable)."""
    current = (epilogue.annotations.get("topic") or [None])[0]
    prior = ((epilogue.previous_annotations or {}).get("topic") or [None])[0]
    if prior and current and prior != current and prior not in NON_TOPIC_LABELS and current not in NON_TOPIC_LABELS:
        return text_message(
            f"This looks like a new topic ({current}), different from where this conversation "
            f"started ({prior}). Consider starting a fresh conversation so each thread stays on one subject."
        )
    return []


# Surface the after-phase labels to the UI as follow-up events after the reply: the built-in
# `annotations_card` renders them as a `rb2.annotations` card, and `topic_shift_notice` adds the
# fresh-thread suggestion when the topic has moved. Both read this turn's labels, so `classify_inline`
# runs the after-phase classification inline (on the response, still cancellable) instead of the
# background task — the one classification then both stores and feeds the card.
app.set_epilogue(annotations_card, topic_shift_notice, classify_inline=True)

app.set_welcome(
    title="What's your message about?",
    message="I classify each message into intent, language, and sensitivity labels — shown as a card "
    "under my reply and stored on the conversation. Switch topics and I'll suggest a fresh thread.",
)
app.set_conversation_starters(
    [
        "Is Tomek Deptuła available in August?",
        "What is the salary of employee Agnieszka Okońska?",
        "Teraz coś zupełnie innego — jak wygląda proces onboardingu?",
    ]
)
app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")


if __name__ == "__main__":
    app.run()
