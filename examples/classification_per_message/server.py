"""Serve the per-message classifiers through the ragbits AG-UI server, with write-time annotations.

Per-message twin of ``examples/classification`` — and a demo of **``before``-phase** write-time
annotations: while the whole-conversation twin classifies *after* the turn commits, here all five
dimensions are classified *before* the agent answers.

1. ``app.use(annotations(...)`` registers ``topic``, ``subject_area``, ``language``, ``sensitive`` and
   ``shift`` as ``phase="before"`` ``Annotator``s. The framework classifies them before the agent
   runs, exposes the labels via ``UserContext.annotations``, and persists them at commit under
   ``metadata.annotations.<name>`` — ``topic``/``language`` keep ``main``/``additional``, the rest
   store single-label ``main``, all accumulate a sticky ``seen`` set (see ``rb2.annotations``).
2. ``@app.agent`` does **not** classify. It reads only ``shift`` from ``user_context.annotations`` and,
   when it is ``new_topic``, streams a fresh-conversation suggestion — the ``before`` phase earning its
   keep by letting the agent act on a label. The shift is judged at the GOAL level, not by comparing
   fine intents (a single goal spans many intents, so a label diff over-fires).
3. ``app.set_epilogue(annotations_card, classify_inline=True)`` renders the turn's labels as a card
   after the reply — reusing the ``before``-phase result already on the ``Epilogue`` (no extra
   classification), so the agent no longer echoes labels in its text.

``subject_area`` is the coarse "bigger topic" (a pure function of ``main_topic``) — the durable "what
is this about" that outlasts the per-message intent churn. ``shift`` is the only conversation-level
dimension (it reads ``turn.conversation``); the framework builds that transcript from the run input
for ``before``-phase annotators.

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/classification_per_message/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=...`` + that provider's key).

Or just run ``mise r examples:classification-per-message`` to start both at once.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import rb2
from ag_ui.core import BaseEvent

# Runnable as a script: examples/classification_per_message/ is sys.path[0], so `agent` imports as a sibling.
from agent import (
    INTENT_LABELS,
    LANGUAGE_LABELS,
    SENSITIVE_LABELS,
    SHIFT_LABELS,
    SUBJECT_AREAS,
    classify_language,
    classify_sensitive,
    classify_shift,
    classify_topics,
    language_labels,
    responder_agent,
    subject_area,
    topic_labels,
)
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.serve import annotations_card, text_message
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
    """Acknowledge the latest message and — only on a genuine shift to a new subject — append a
    fresh-conversation suggestion.

    The agent does NOT classify: the five `before`-phase annotators ran before this function. It reads
    just ``shift`` from ``user_context.annotations`` (single-label; its annotator returns ``continue``
    on turn 1, so the suggestion can never fire on the first turn). The rest of the labels are shown to
    the user by the epilogue's annotations card, not echoed here.
    """
    changed = (user_context.annotations.get("shift") or ["continue"])[0] == "new_topic"

    async with responder_agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event

    if changed:
        for event in text_message(
            "\n\nThis message looks like a new subject, unrelated to what this conversation has been "
            "about. Consider starting a fresh conversation so each thread stays on one goal."
        ):
            yield event


# All five dimensions are `before`-phase async annotators: the framework classifies them BEFORE the
# agent answers, hands the labels to the agent via `UserContext.annotations`, and persists them.
# `topic`/`subject_area`/`language`/`sensitive` classify the turn's own user message (`turn.user_text`);
# `shift` needs conversation context, so it reads `turn.conversation` (the framework fills it from the
# run input for `before`-phase annotators).
async def _classify_topic(turn: TurnText) -> list[str]:
    return topic_labels(await classify_topics(turn.user_text or ""))


async def _classify_subject_area(turn: TurnText) -> str:
    # A pure function of the message's `main_topic`; classifies topic itself (the memo cache that let
    # it reuse the `topic` annotator's call was removed, so this is a second topic classification per
    # turn — the provider's stable-prefix cache softens the repeat).
    return subject_area((await classify_topics(turn.user_text or "")).main_topic)


async def _classify_language(turn: TurnText) -> list[str]:
    return language_labels(await classify_language(turn.user_text or ""))


async def _classify_sensitive(turn: TurnText) -> str:
    return await classify_sensitive(turn.user_text or "")


async def _classify_shift(turn: TurnText) -> str:
    return (await classify_shift(turn.conversation or turn.user_text or "")).verdict


app.use(
    annotations(
        # topic/language are ranked multi-label: they keep the default `ranked_labels` render, which
        # stores `main` (element 0) + `additional`. sensitive/subject_area/shift are single-label, so
        # they render with `single_label` — just `main`, no always-empty `additional`.
        topic=Annotator(labels=INTENT_LABELS, classify=_classify_topic, phase="before", version="v1"),
        subject_area=Annotator(
            labels=SUBJECT_AREAS, classify=_classify_subject_area, render=single_label, phase="before", version="v1"
        ),
        language=Annotator(labels=LANGUAGE_LABELS, classify=_classify_language, phase="before", version="v1"),
        sensitive=Annotator(
            labels=SENSITIVE_LABELS, classify=_classify_sensitive, render=single_label, phase="before", version="v1"
        ),
        shift=Annotator(
            labels=SHIFT_LABELS, classify=_classify_shift, render=single_label, phase="before", version="v1"
        ),
    )
)

# Render the (before-phase) labels as a card after the reply. `classify_inline=True` makes the
# post-commit annotation reuse this turn's already-computed before-phase labels onto the `Epilogue`
# (no re-classification) so `annotations_card` can emit them before the stream closes.
app.set_epilogue(annotations_card, classify_inline=True)

app.set_welcome(
    title="What's your message about?",
    message="I label each message with its intent, subject area, language, and sensitivity — shown as "
    "a card under my reply and stored on the conversation. Keep drilling into one subject and I'll stay "
    "quiet; pivot to an unrelated one and I'll suggest starting a fresh thread.",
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
