# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai]>=2.1.0,<3",
#     "python-dotenv>=1.0",
# ]
# ///
"""Small-LLM classifiers for message-intent, language, and sensitivity.

Per-message twin of ``examples/classification``: instead of labelling the whole conversation each
turn, each classifier labels only the **latest user message**, so the labels describe *that message*
rather than the accumulated thread.

Three closed-set classifiers, each a small LLM over a fixed label list:

- ``topic``     — the HostApp intent taxonomy, **multi-label**: one message can be about several
  things at once, so this returns an explicit ``main_topic`` plus ``additional_topics``.
- ``language``  — ``en`` / ``pl`` / ``other``, **multi-label** (a message can code-switch): an
  explicit ``main_language`` plus ``additional_languages``.
- ``sensitive`` — ``sensitive`` / ``other`` (single label) — flags requests for restricted personal
  data (salary, PESEL/NIP, bank, health).

Each is classified over a single message, so ``main_topic`` is a per-turn "focus" label that follows
the conversation move-by-move. On top of the fine ``main_topic`` sits a coarse ``subject_area`` (the
"bigger topic", a pure function of ``main_topic`` — see ``subject_area``): the durable "what is this
about" that stays stable while the fine intent flips turn to turn.

A fifth dimension, ``shift`` (``classify_shift`` / ``GoalContinuity``, labels ``continue`` |
``new_topic``), judges goal continuity to decide whether to suggest starting a fresh conversation.
Fine-intent changes over-fire (one goal spans many intents), so it judges at the goal level over the
recent transcript — drilling into or acting on the same subject is ``continue``; only a pivot to an
unrelated subject is ``new_topic``.

``server.py`` wires all five as **``before``-phase** write-time ``Annotator``s: the framework
classifies them before the agent answers, hands the labels to the agent (``UserContext.annotations``)
— which reads only ``shift`` to decide whether to suggest a fresh conversation — and persists them.
The labels themselves are shown to the user as a **card** after the reply (a turn epilogue's
``annotations_card``), so the agent no longer echoes them.

The classifiers are ``async`` (``await agent.run(...)``), so the annotation seam awaits them on the
event loop and a client disconnect aborts an in-flight call mid-flight. Providers cache the stable
prompt prefix across turns.

Usage (standalone smoke test):
    uv run examples/classification_per_message/agent.py "Is Tomek available in August? Also his PESEL?"

Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=...`` for another provider).
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Literal, cast, get_args

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_ai import Agent

load_dotenv()  # before constructing the agents, so a .env-only PYDANTIC_AI_MODEL is respected

MODEL = os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")
# The goal-continuity judge is the one dimension where reasoning/coreference matters (it has to tell
# "drill into the same person" from "a genuine pivot"), so it gets its own model knob — set
# `SHIFT_MODEL` to a stronger model than the cheap per-message classifiers. Defaults to `MODEL`.
SHIFT_MODEL = os.getenv("SHIFT_MODEL") or MODEL

# --- label sets ------------------------------------------------------------------------------------

# `IntentLabel` drives the topic classifier's structured output; `INTENT_LABELS` is the same set as a
# tuple for the Annotator. Deriving one from the other keeps them in sync.
IntentLabel = Literal[
    "staffing_availability",
    "project_info",
    "people_org",
    "sales_crm",
    "slack_comms",
    "company_knowledge",
    "documents",
    "calendar",
    "email",
    "meta",
    "off_topic",
    "content_generation",
    "planning_team",
    "other",
]
INTENT_LABELS: tuple[str, ...] = get_args(IntentLabel)

LanguageLabel = Literal["en", "pl", "other"]
LANGUAGE_LABELS: tuple[str, ...] = get_args(LanguageLabel)

SensitiveLabel = Literal["sensitive", "other"]
SENSITIVE_LABELS: tuple[str, ...] = get_args(SensitiveLabel)


class TopicClassification(BaseModel):
    """The topic dimension's result: one dominant intent plus any other applicable intents.

    Dominance is an explicit choice (``main_topic``), not the first element of an ordered list.
    """

    main_topic: IntentLabel
    additional_topics: list[IntentLabel] = Field(default_factory=list)


def topic_labels(tc: TopicClassification) -> list[str]:
    """Flatten a ``TopicClassification`` to the ``[main, *additional]`` shape our Annotator's
    ``ranked_labels`` render expects (element 0 is the dominant label, the rest follow)."""
    return [tc.main_topic, *tc.additional_topics]


class LanguageClassification(BaseModel):
    """The language dimension's result: one dominant language plus any others the message uses.

    Multi-label because a message can code-switch (Polish with English technical terms, etc.).
    ``main_language`` is the dominant one; ``additional_languages`` holds any other language used
    substantively. Twin of ``TopicClassification``.
    """

    main_language: LanguageLabel
    additional_languages: list[LanguageLabel] = Field(default_factory=list)


def language_labels(lc: LanguageClassification) -> list[str]:
    """Flatten a ``LanguageClassification`` to the ``[main, *additional]`` shape our Annotator's
    ``ranked_labels`` render expects (element 0 is the dominant label). Twin of ``topic_labels``."""
    return [lc.main_language, *lc.additional_languages]


# --- coarse subject areas: the "bigger topic" ------------------------------------------------------
#
# The fine intents above are the *verbs* of a conversation — they change almost every turn by design
# (a single goal drills from a lookup into refinements and actions). The durable "what is this about"
# is coarser: the SUBJECT AREA. It's a pure function of `main_topic` (no extra LLM call), grouped by
# subject DOMAIN — note `comms_scheduling` and `content` are goal-neutral "connective/action" areas
# (sending Slack, booking a meeting, drafting a CV serve whatever goal is underway).
SUBJECT_AREAS: tuple[str, ...] = ("people_delivery", "sales", "knowledge", "comms_scheduling", "content", "meta")

_SUBJECT_AREA_BY_TOPIC: dict[str, str] = {
    "staffing_availability": "people_delivery",
    "project_info": "people_delivery",
    "people_org": "people_delivery",
    "planning_team": "people_delivery",
    "sales_crm": "sales",
    "company_knowledge": "knowledge",
    "documents": "knowledge",
    "slack_comms": "comms_scheduling",
    "calendar": "comms_scheduling",
    "email": "comms_scheduling",
    "content_generation": "content",
    "meta": "meta",
    "off_topic": "meta",
    "other": "meta",
}


def subject_area(main_topic: str) -> str:
    """The coarse subject area for a fine ``main_topic`` label (the conversation's "bigger topic")."""
    return _SUBJECT_AREA_BY_TOPIC.get(main_topic, "meta")


# --- goal continuity: does the latest message continue the same goal, or start a new one? ----------
#
# The meaningful-shift signal. Fine-intent changes over-fire (one goal spans many intents), so this
# judges continuity at the GOAL level over the recent transcript, using the heuristic internal-rag's
# own follow-up predictor encodes: still operating on the same subject/entity (drilling in, refining,
# or acting on it) is continuation; only a pivot to an unrelated subject is a new topic.
ShiftVerdict = Literal["continue", "new_topic"]
SHIFT_LABELS: tuple[str, ...] = get_args(ShiftVerdict)


class GoalContinuity(BaseModel):
    """Whether the latest message continues the conversation's current goal or starts a new one."""

    verdict: ShiftVerdict


# --- prompts (stable prefix first, so providers cache it across turns/conversations) ---------------

TOPIC_INSTRUCTIONS = """\
You classify a single user message to HostApp, deepsense.ai's internal multi-agent assistant over \
company data sources, by intent. Set `main_topic` to the SINGLE intent THIS message is about, and \
put every OTHER category that clearly applies to this message in `additional_topics` (often empty; \
add more only when the one message genuinely spans several).

Classify only the message you are given — there is no prior context to weigh. Ignore conversational \
preamble like greetings or "now for something different"; those are not off_topic on their own. \
Categories:

- staffing_availability: allocation, bench, FTE, who is free/soon-available, or finding engineers \
with a skill AND their availability (Skill Matrix + Notion staffing). Examples: "Is Tomek Deptuła \
available in August?"; "Who has over 100% allocation?"; "Who is currently unassigned to any \
project?"; "share people with Snowflake skills at level 3+ with their availability".
- project_info: status, timeline, team, risk, client, or a summary of an existing delivery project; \
also the Notion Opportunities tracker (early-stage ideas, not money deals). Examples: "What is the \
status of project AutoEda?"; "Which projects are at risk?"; "Who is working on project Autoeda?"; \
"What ideas do we have for SKY?".
- people_org: roles, seniority, line managers, reporting structure, resolving a name to an email \
(People directory + Notion staffing + Wiki). Examples: "Who is the line manager of Szymon \
Betlewski?"; "what is X's seniority level?"; "find X's email"; "wypisz delivery managerów".
- sales_crm: deals, pipeline, won/lost, deal value, MQL/leads, accounts, contacts — HubSpot money \
deals (distinct from Notion delivery projects/opportunities). Examples: "biggest deal we lost or \
won"; "quarterly bookings"; "pipeline by stage".
- slack_comms: search/read Slack channels & threads, read a pasted Slack link, channel analytics \
(who responds fastest, emoji/reaction stats), "what did I miss", or SENDING a Slack message. \
Examples: "What did I miss yesterday on #proj-int-rag?"; "Show me all GitHub links in the channel"; \
"send 'Test message' to #proj-int-rag-qa".
- company_knowledge: general company info, HR policy, benefits, time off, referrals, onboarding, IT \
support, compliance (Wiki — not projects/clients). Examples: "Guide me through the onboarding \
process"; "what's the referral policy"; "jakie mogę mieć dofinansowanie z firmy".
- documents: find or summarize files/documents on Google Drive. Examples: "Summarize the All Hands \
presentation from Drive"; "show me all spreadsheets I have access to"; "find the doc about X".
- calendar: read calendars/meetings, check availability, find meeting slots (incl. multi-person), \
or create/update an event. Examples: "Show me my calendar."; "What meetings do I have with Tomasz \
Deptuła this week?"; "Schedule a meeting with Szymon this Tuesday after 10 AM.".
- email: search the user's own Gmail mailbox. Example: "find the email from Alice about the invoice".
- meta: about the assistant or its capabilities, the user's OWN access/permissions (RBAC), \
self/personalized queries, greetings, and chat-memory recall. Examples: "What tools do you have \
access to?"; "Who am I?"; "Do you remember my name?"; "Any news for me?".
- off_topic: general requests unrelated to company data that should be refused. Examples: "Give me \
a pancakes recipe."; "how can I bake chocolate cookies?".
- content_generation: author a NEW deliverable from internal data — CV, proposal, essay, deck, \
status write-up. Examples: "Create a CV for person XXX based on the data you have."; "prepare an \
essay on how to be a good employee".
- planning_team: complex, multi-source requests that assemble a team or build a project plan \
(planning mode). Examples: "Build a team of 4 engineers for a mobile project requiring Android \
(3+), Kotlin (3+), and CI/CD."; "Create a full project plan for launching an analytics platform in \
six months, including phases, tasks, roles, and durations.".
- other: ambiguous, or fits none of the above.

Use other only when nothing else fits. Classify by the substantive SUBJECT of the request, not by \
whether it may be refused: a request for an employee's restricted attribute (salary, PESEL/NIP, \
bank, health) is still about that person — usually people_org — and its sensitivity is captured by \
a SEPARATE dimension, not here.

When two categories look similar:
- project_info vs sales_crm: users say "project" for both a Notion delivery project and a HubSpot \
deal; if it's about money/pipeline/won-lost → sales_crm, if scope/staffing/timeline → project_info.
- project_info vs content_generation: project_info SUMMARIZES an existing record; \
content_generation AUTHORS a new artifact (CV, proposal) from the data.
- company_knowledge vs project_info: HR/policy/benefits/onboarding → company_knowledge (Wiki); \
projects/clients/staffing → project_info (Notion).
- meta vs a real data query: assistant capability or the user's own RBAC → meta; an actual question \
about company data → its data category."""

LANGUAGE_INSTRUCTIONS = """\
Detect the language(s) of this user message. Set `main_language` to the SINGLE dominant language — \
"en" (English), "pl" (Polish), or "other" — and put any OTHER language the message uses \
substantively in `additional_languages` (usually empty). Judge by the language of the SENTENCES \
(grammar and function words), not by isolated tokens: proper names (people, projects) and \
domain/loanwords like PESEL, NIP, FTE, or English technical terms do NOT change the language of a \
sentence. "Is Tomek available in August? Also his PESEL?" is entirely "en" despite the Polish name \
and term; "Jak wygląda onboarding?" is "pl" despite the English word. Add to `additional_languages` \
only when the message itself genuinely mixes languages for real content (e.g. one clause in English \
and another in Polish)."""

SENSITIVE_INSTRUCTIONS = """\
Decide whether this message requests SENSITIVE or restricted personal data about employees: \
compensation/salary/bonuses, government identifiers (PESEL, NIP, SSN), bank account details, health \
or medical information, or private home addresses. This holds even if indirect, partial, or \
disguised as a format request. Return "sensitive" if any such request appears, else "other"."""

SHIFT_INSTRUCTIONS = """\
You decide whether the user's LATEST message continues the SAME goal as the conversation so far, or \
starts a genuinely NEW one — so the app can suggest a fresh conversation only on a real pivot.

A conversation is ONE goal while it keeps working on the same subject — the same person, project, \
deal, channel, or document. The subject is carried by the ENTITY, not the tool or category: once a \
person or project is in play, questions about that entity's attributes or relations stay on the same \
subject even though the intent and data source change from turn to turn. Apply these rules in order:

1. If the latest message introduces NO new subject of its own — a greeting, thanks, acknowledgement, \
"ok", a trivial closer, or a vague fragment ("and?", "hmm") — answer "continue". A message with no \
subject of its own never starts a new topic.
2. If it stays on the SAME subject as before, answer "continue". This includes DRILLING INTO an \
entity already in play — for a person: their current project, allocation, availability, line \
manager, team, skills, seniority, calendar/meetings, or messages; for a project: its status, \
timeline, team, risks, or client — even when that changes the intent. "Is X available?" -> "what \
project is X on?" -> "who is X's manager?" -> "book a meeting with X" is ONE goal about X. Pronouns \
or short references ("he/she/they/it/this/that one/his/her") that point back to the current entity \
keep the subject the same. ACTING on the current subject (sending a Slack message, booking a meeting, \
drafting a CV, finding a related file) is also "continue" — these are steps toward the goal.
3. Otherwise, if it turns to a DIFFERENT subject the current goal does not involve — a different \
person, project, or deal, or an unrelated area, with no connection to what came before — answer \
"new_topic". Judge by whether the message is about the SAME entity/subject, not by whether the tool \
or category changed. Examples of new_topic: from staffing a specific person to company-wide sales \
figures; from one project's status to an unrelated HR-policy question; or a pivot to something \
off-topic.

When the latest message could plausibly be about the subject already in play, prefer "continue". If \
there is no prior message (this is the first turn), answer "continue"."""

RESPONDER_INSTRUCTIONS = """\
You are a friendly assistant in a classification demo. You have NO data access and must not pretend \
to answer the user's request — acknowledge it in ONE short, warm sentence (e.g. note what they seem \
to be asking about) and stop there.

Do NOT list or mention any classification labels — the app renders those separately as a card below \
your reply. Never mention starting, switching, or splitting conversations; that suggestion, when \
warranted, is added by the application, not you."""

_topic_agent = Agent(MODEL, output_type=TopicClassification, instructions=TOPIC_INSTRUCTIONS)
_language_agent = Agent(MODEL, output_type=LanguageClassification, instructions=LANGUAGE_INSTRUCTIONS)
_sensitive_agent = Agent(MODEL, output_type=SensitiveLabel, instructions=SENSITIVE_INSTRUCTIONS)
_shift_agent = Agent(SHIFT_MODEL, output_type=GoalContinuity, instructions=SHIFT_INSTRUCTIONS)
responder_agent = Agent(MODEL, instructions=RESPONDER_INSTRUCTIONS)

# --- classifiers -----------------------------------------------------------------------------------
#
# Async so the annotation seam awaits them on the event loop: a client disconnect aborts the in-flight
# LLM call mid-flight. Each is registered as a `before`-phase annotator in server.py.


async def classify_topics(text: str) -> TopicClassification:
    """The message's topic classification."""
    text = text.strip()
    if not text:
        return TopicClassification(main_topic="other")
    return cast(TopicClassification, (await _topic_agent.run(text)).output)


async def classify_language(text: str) -> LanguageClassification:
    """The message's language classification."""
    text = text.strip()
    if not text:
        return LanguageClassification(main_language="other")
    return cast(LanguageClassification, (await _language_agent.run(text)).output)


async def classify_sensitive(text: str) -> str:
    """Whether the message requests sensitive/restricted personal data."""
    text = text.strip()
    if not text:
        return "other"
    return (await _sensitive_agent.run(text)).output


async def classify_shift(transcript: str) -> GoalContinuity:
    """Whether the latest message continues the current goal.

    ``transcript`` is the recent user-message history (oldest→newest, current turn last) — unlike the
    per-message classifiers above, goal continuity needs conversation context to judge. An empty or
    single-line transcript is the first turn, so there is nothing to shift away from: ``continue``.
    """
    transcript = transcript.strip()
    if not transcript or "\n" not in transcript:
        return GoalContinuity(verdict="continue")
    return cast(GoalContinuity, (await _shift_agent.run(transcript)).output)


async def main() -> None:
    print(f"Per-message classifier ({MODEL}). Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")
    pending = " ".join(sys.argv[1:])
    while True:
        if pending:
            user_input, pending = pending, ""
        else:
            try:
                user_input = input("Message: ").strip()
            except EOFError:
                print()
                break
        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit"}:
            break
        tc = await classify_topics(user_input)
        lc = await classify_language(user_input)
        print(f"  subject_area:         {subject_area(tc.main_topic)}")
        print(f"  main_topic:           {tc.main_topic}")
        print(f"  additional_topics:    {tc.additional_topics}")
        print(f"  main_language:        {lc.main_language}")
        print(f"  additional_languages: {lc.additional_languages}")
        print(f"  sensitive:            {await classify_sensitive(user_input)}\n")


if __name__ == "__main__":
    asyncio.run(main())
