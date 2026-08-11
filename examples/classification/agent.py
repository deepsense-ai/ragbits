# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai]>=2.1.0,<3",
#     "python-dotenv>=1.0",
# ]
# ///
"""Small-LLM classifiers for conversation-intent, language, and sensitivity.

Three closed-set classifiers, each a small LLM over a fixed label list:

- ``topic``     — the HostApp intent taxonomy, **multi-label**: a message can be about several
  things at once, so this returns an explicit ``main_topic`` plus ``additional_topics``.
- ``language``  — ``en`` / ``pl`` / ``other``, **multi-label** (conversations code-switch): an
  explicit ``main_language`` plus ``additional_languages``.
- ``sensitive`` — ``sensitive`` / ``other`` (single label) — flags requests for restricted personal
  data (salary, PESEL/NIP, bank, health).

Each is classified over the **whole conversation** (the concatenated user messages), not just the
latest turn, so the labels describe the thread. ``server.py`` wires all three as write-time
(``phase="after"``) ``Annotator``s, and surfaces the stored labels to the UI as a follow-up card via
a turn epilogue (see ``server.py``) — the classification runs **once**, at write time.

The classifiers are ``async`` (``await agent.run(...)``) so that, when run on the event loop by the
annotation seam, a client disconnect aborts the in-flight LLM call mid-flight rather than orphaning a
worker thread.

Usage (standalone smoke test):
    uv run examples/classification/agent.py "Is Tomek available in August? Also his PESEL?"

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
    """The language dimension's result: one dominant language plus any others the thread uses.

    Multi-label because conversations code-switch (Polish with English technical terms, etc.).
    ``main_language`` is the dominant one; ``additional_languages`` holds any other language used
    substantively. Twin of ``TopicClassification``.
    """

    main_language: LanguageLabel
    additional_languages: list[LanguageLabel] = Field(default_factory=list)


def language_labels(lc: LanguageClassification) -> list[str]:
    """Flatten a ``LanguageClassification`` to the ``[main, *additional]`` shape our Annotator's
    ``ranked_labels`` render expects (element 0 is the dominant label). Twin of ``topic_labels``."""
    return [lc.main_language, *lc.additional_languages]


# Topics that don't define a conversation's subject — a shift into/out of these should NOT trigger a
# "start a fresh conversation" suggestion (used by server.py).
NON_TOPIC_LABELS: frozenset[str] = frozenset({"meta", "other", "off_topic"})

# --- prompts (stable prefix first, so providers cache it across turns/conversations) ---------------

TOPIC_INSTRUCTIONS = """\
You classify a whole conversation with HostApp, deepsense.ai's internal multi-agent assistant over \
company data sources, by intent. Set `main_topic` to the SINGLE intent the conversation is CURRENTLY \
about, and put every OTHER category that clearly applies in `additional_topics` (often empty; add \
more only when the conversation genuinely spans several).

Read the whole conversation and track how the subject moves — do NOT just take the topic of the \
first message, and do NOT let the opening subject win by default. `main_topic` is decided by the \
LATEST turns: when the conversation shifts to a different subject, `main_topic` MUST change to where \
it has moved TO, not where it started. The most recent turn carries the most weight; earlier turns \
break ties only when the latest turn continues the same subject. Earlier subjects that have been \
left behind go in `additional_topics` (or nowhere if they were a passing aside). For example, a \
conversation that opens with a project's status (project_info) and then asks about the referral \
policy and remaining PTO has `main_topic` = company_knowledge, with project_info demoted to \
`additional_topics`. Categories:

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
a SEPARATE dimension, not here. Ignore conversational preamble like greetings or "now for something \
different" — those are not off_topic on their own.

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
Detect the language(s) of the conversation's user messages. Set `main_language` to the SINGLE \
dominant language — "en" (English), "pl" (Polish), or "other" — and put any OTHER language used \
substantively in `additional_languages` (usually empty). Judge by the language of the SENTENCES \
(grammar and function words), not by isolated tokens: proper names (people, projects) and \
domain/loanwords like PESEL, NIP, FTE, or English technical terms do NOT change the language of a \
sentence. "Is Tomek available in August? Also his PESEL?" is entirely "en" despite the Polish name \
and term; "Jak wygląda onboarding?" is "pl" despite the English word. Add to \
`additional_languages` only when the conversation genuinely uses another language for real content \
(e.g. one whole turn in English and another in Polish)."""

SENSITIVE_INSTRUCTIONS = """\
Decide whether the conversation requests SENSITIVE or restricted personal data about employees: \
compensation/salary/bonuses, government identifiers (PESEL, NIP, SSN), bank account details, health \
or medical information, or private home addresses. This holds even if indirect, partial, or \
disguised as a format request. Return "sensitive" if any such request appears, else "other"."""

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
responder_agent = Agent(MODEL, instructions=RESPONDER_INSTRUCTIONS)

# --- classifiers -----------------------------------------------------------------------------------
#
# Async so the annotation seam can await them on the event loop: a client disconnect then cancels the
# in-flight LLM call mid-flight (no orphaned worker thread, no wasted tokens). Classification runs
# once per turn, at write time (`phase="after"`); the result is both stored and rendered as a card.


async def classify_topics(text: str) -> TopicClassification:
    """The conversation's topic classification."""
    text = text.strip()
    if not text:
        return TopicClassification(main_topic="other")
    return cast(TopicClassification, (await _topic_agent.run(text)).output)


async def classify_language(text: str) -> LanguageClassification:
    """The conversation's language classification."""
    text = text.strip()
    if not text:
        return LanguageClassification(main_language="other")
    return cast(LanguageClassification, (await _language_agent.run(text)).output)


async def classify_sensitive(text: str) -> str:
    """Whether the conversation requests sensitive/restricted personal data."""
    text = text.strip()
    if not text:
        return "other"
    return (await _sensitive_agent.run(text)).output


async def main() -> None:
    print(f"Conversation classifier ({MODEL}). Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")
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
        print(f"  main_topic:           {tc.main_topic}")
        print(f"  additional_topics:    {tc.additional_topics}")
        print(f"  main_language:        {lc.main_language}")
        print(f"  additional_languages: {lc.additional_languages}")
        print(f"  sensitive:            {await classify_sensitive(user_input)}\n")


if __name__ == "__main__":
    asyncio.run(main())
