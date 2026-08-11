# Continuity test scenarios

Hand-run scenarios for the goal-continuity (`shift`) judge in this example — the one that decides
whether to suggest *"start a fresh conversation"*. Each scenario is a sequence of user messages to
send **in order, in one conversation**; the tables give the expected per-turn verdict.

## How to run

1. Start the demo: `mise r examples:classification-per-message` (`OPENAI_API_KEY` set — no
   database service needed),
   then open http://localhost:5173.
2. Send each message in the scenario **in order** within the **same** conversation.
3. Watch the reply. When `shift.main == new_topic`, the app appends:
   > *This message looks like a new subject … Consider starting a fresh conversation …*
   On `continue` there is no such line.

To see the stored labels (including `shift`), stop the server (the embedded database file has one
exclusive writer) and read it directly:
```bash
uv run python -c "
from rb2.history.db import open_database
from rb2.db import Database
with open_database().read() as view:
    key, row = view.prefix(CONVERSATIONS, 'demo-tenant')[-1]
    print(key[1], (row.get('metadata') or {}).get('annotations', {}).get('shift'))
"
```

> The standalone CLI (`uv run agent.py "…"`) classifies a **single** message, so it can't exercise
> `shift` — continuity needs the multi-turn conversation the served demo provides.
>
> Verdicts below were checked against the default `openai:gpt-4o-mini`. They are LLM judgments, so a
> borderline turn can vary run to run; point `SHIFT_MODEL` at a stronger model for firmer results.
> Turn 1 is always `continue` (there is no prior message to shift away from).

---

## Scenario 1 — Coherent multi-step goal → never suggests

One goal about one person (Tomek), drilling across many intents and ending in an action. Tests that
same-entity drill-downs and an action turn stay **one** goal.

| Turn | User message | `topic` | `shift` | Suggestion? |
|---|---|---|---|---|
| 1 | Is Tomek Deptuła available in August? | staffing_availability | continue | — |
| 2 | What project is he working on? | project_info | continue | — |
| 3 | When does that project end? | project_info | continue | — |
| 4 | What are his top skills? | people_org | continue | — |
| 5 | Book a 30-minute meeting with him next week | calendar | continue | — |

**Expected:** no fresh-conversation suggestion at any turn. `subject_area` stays `people_delivery`
(then `comms_scheduling` on the booking) while `topic.main` churns — but the goal never changes.

## Scenario 2 — Deep-dive then a real pivot → suggests once

A project deep-dive, then an unrelated jump to sales. Tests that a pivot to a **different subject in
a different area** fires — even though both are legitimate work questions.

| Turn | User message | `topic` | `shift` | Suggestion? |
|---|---|---|---|---|
| 1 | What is the status of project AutoEda? | project_info | continue | — |
| 2 | Who is on the team? | project_info | continue | — |
| 3 | Any risks flagged for it? | project_info | continue | — |
| 4 | What was our biggest deal last quarter? | sales_crm | **new_topic** | **yes** |

**Expected:** the suggestion fires on turn 4 (project delivery → sales pipeline is a genuine pivot).

## Scenario 3 — Off-topic aside → suggests on the aside

A staffing thread interrupted by an off-topic request. Tests that an off-topic message fires
immediately (there is no hysteresis — a one-off aside is treated as a new subject).

| Turn | User message | `topic` | `shift` | Suggestion? |
|---|---|---|---|---|
| 1 | Which projects is Szymon Betlewski working on? | project_info | continue | — |
| 2 | Who is his line manager? | people_org | continue | — |
| 3 | Give me a pancakes recipe | off_topic | **new_topic** | **yes** |

**Expected:** the suggestion fires on turn 3. (If you then return to Szymon, expect another
`new_topic` on the way back — each turn is judged against the whole transcript, and the immediately
prior turn was off-topic. Hysteresis — only firing after a shift persists — would smooth this; it's
an easy tunable, see the README.)

## Scenario 4 — Bilingual, same entity → never suggests

The same person across Polish and English. Tests that continuity is **language-agnostic** — a
code-switch does not read as a subject change.

| Turn | User message | `language` | `shift` | Suggestion? |
|---|---|---|---|---|
| 1 | Czy Tomek Deptuła jest dostępny w sierpniu? | pl | continue | — |
| 2 | What project is he working on? | en | continue | — |
| 3 | Kto jest jego line managerem? | pl | continue | — |

**Expected:** no suggestion — every turn is about Tomek regardless of language.

---

## Known limitation — topic threads without an entity anchor

The judge anchors continuity on an **entity** (a person, project, deal, channel, document). HR /
company-knowledge questions have no such anchor, so successive *related* policy questions can each
read as a different subject and fire `new_topic`, even though a user would consider them one thread:

| Turn | User message | `topic` | `shift` (observed) |
|---|---|---|---|
| 1 | Guide me through the onboarding process | company_knowledge | continue |
| 2 | What is the referral bonus policy? | company_knowledge | **new_topic** |
| 3 | How much PTO do I have? | company_knowledge | **new_topic** |

This is expected given the current design (see the README's *Meaningful shift detection*). Options if
it matters: broaden the judge to treat a stable `subject_area` as a weak anchor, add hysteresis, or
use a stronger `SHIFT_MODEL`.
