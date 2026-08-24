# Per-message classifier + write-time annotations

Per-message twin of [`../classification/`](../classification/README.md). Each classifier labels
**only the latest user message** each turn — so the stored labels describe *that message*, not the
accumulated thread, and `main_topic` is a per-turn "focus" label that follows the conversation
move-by-move.

It also demonstrates **`before`-phase annotators**: where the whole-conversation twin classifies
*after* the turn commits, here all five dimensions are classified by the framework **before the agent
answers** and handed to the agent as a content-free context block (`before_labels()`). The agent classifies nothing itself
— it reads just `shift` to decide its "start a fresh conversation" suggestion; the labels themselves
are persisted and shown as a **card after the reply** (a turn epilogue, like the whole-conversation
twin). This shows a two-level topic model (fine `topic` + coarse `subject_area`) and goal-level shift
detection (see *Meaningful shift detection* below).

- **`agent.py`** — small-LLM classifiers over closed label sets (the annotator callables):
  - `topic` — the HostApp intent taxonomy, **multi-label** (`output_type=TopicClassification` with an
    explicit `main_topic` + `additional_topics`): one message can be about several things at once.
  - `subject_area` — the coarse "bigger topic" (`people_delivery` / `sales` / `knowledge` /
    `comms_scheduling` / `content` / `meta`), a pure static map over `main_topic` — the durable "what
    is this about" that stays put while the fine intent churns. (Its annotator classifies `topic` to
    get `main_topic`; with the memo cache removed that is a second topic call per turn.)
  - `language` — `en` / `pl` / `other`, also **multi-label** (`output_type=LanguageClassification`
    with `main_language` + `additional_languages`): a message can code-switch.
  - `sensitive` — `sensitive` / `other` (salary, PESEL/NIP, bank, health).
  - `shift` — a goal-continuity judge (`continue` / `new_topic`) over the conversation-so-far; the one
    dimension that needs conversation context (and the only one whose accuracy hinges on reasoning /
    coreference — telling "drill into the same person" from "a genuine pivot").

  Model defaults to `openai:gpt-4o-mini`; override all classifiers with `PYDANTIC_AI_MODEL`. The
  `shift` judge has its own knob, `SHIFT_MODEL` (defaults to `PYDANTIC_AI_MODEL`), so you can point
  just the judge at a stronger model without paying for it on the cheap per-message dimensions —
  e.g. `SHIFT_MODEL=openai:gpt-4o` or `SHIFT_MODEL=anthropic:claude-haiku-4-5-20251001`.
- **`server.py`** — serves the agent through the `ragbits` AG-UI stack and registers all five as
  `phase="before"` `Annotator`s via `app.use(annotations(...))`. The agent reads
  `before_labels()` instead of classifying.

## What it demonstrates

**`before`-phase annotation.** Before the agent answers, the framework classifies the five
dimensions, hands their labels to the agent (`before_labels()`, off the turn's capability set), and at commit merges them
into `conversations.metadata.annotations`:

```json
{
  "topic":        {"main": "company_knowledge", "additional": [], "seen": ["people_org", "company_knowledge"], "version": "v1", "turn_index": 1},
  "subject_area": {"main": "knowledge", "seen": ["people_delivery", "knowledge"], "version": "v1", "turn_index": 1},
  "language":     {"main": "pl", "additional": ["en"], "seen": ["en", "pl"], "version": "v1", "turn_index": 1},
  "sensitive":    {"main": "other", "seen": ["other", "sensitive"], "version": "v1", "turn_index": 1},
  "shift":        {"main": "new_topic", "seen": ["continue", "new_topic"], "version": "v1", "turn_index": 1}
}
```

- `*.main` describe the **latest message** — on `turn_index` 1 above they reflect message 2, even
  though message 1 was about `people_org` (`people_delivery`).
- `topic` and `language` are **multi-label** — each classifier explicitly picks a `main_*` label and
  `additional_*` (not an ordered list); the single-label `sensitive`/`subject_area`/`shift` dimensions
  store just `main`.
- `seen` accumulates every label the conversation ever received — sticky. For `shift`, `"new_topic"
  in seen` marks a conversation that pivoted at least once.
- Only closed-set labels are stored — never the message text.

**The agent does not classify, and the labels render as a card.** The agent streams a short
acknowledgement and reads only `shift` from `before_labels()` (the content-free `{name:
[labels]}` map the framework filled from the `before` annotators), appending the fresh-conversation
suggestion when `shift == "new_topic"`. The labels themselves are shown as a card **after** the reply:
`app.set_epilogue(annotations_card, classify_inline=True)` reuses the turn's `before`-phase labels
(already on the `Epilogue`, no re-classification) and emits a `ragbits.annotations` event the frontend
renders below the message. The card is live-only — it does not replay on history reload; the labels
persist in `metadata.annotations` (above).

**Meaningful shift detection.** The problem with per-message intent labels is that a single coherent
goal deliberately spans many of them — *"which projects is Szymon on?" → "reserve him?" → "his line
manager?" → "book a meeting with him"* is one goal about Szymon across four intents. Comparing
consecutive intents would nag on every step. Instead the `shift` annotator judges goal continuity at
the GOAL level over the conversation-so-far, returning `continue` or `new_topic`: drilling into or
*acting on* the same subject (sending Slack, booking a meeting, drafting a CV) is `continue`; only a
pivot to an unrelated subject is `new_topic`. The app appends the fresh-conversation suggestion
(deterministically, never on turn 1 — the judge answers `continue` when there is no prior message)
only on `new_topic`. (Firing is immediate; requiring a shift to persist a turn — hysteresis — would
suppress one-off asides, an easy tunable.)

**One classification per turn (mostly).** Each `before`-phase annotator classifies once, on the loop,
so a client disconnect aborts an in-flight call. `subject_area` is a pure function of `topic`, so its
annotator classifies topic a second time (the memo cache that deduped this was removed for a cleaner
example); the provider's stable-prefix cache softens the repeat.

## Run it

```bash
mise r examples:classification-per-message
```

Starts the AG-UI server (`server.py`) and the chat frontend together at http://localhost:5173.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=...` + that provider's key). No database service is needed:
history persists to an embedded database file created on first run. A repo-root `.env` is picked up automatically.

### Standalone classifiers (no server, no database)

`agent.py` carries its own [PEP 723](https://peps.python.org/pep-0723/) dependency block and prints
the subject area, topic (main + additional), language (main + additional), and sensitivity for a
message:

```bash
uv run examples/classification_per_message/agent.py "Find an available MLE and draft their CV"   # subject_area: people_delivery; main_topic: staffing_availability; additional_topics: [content_generation]
uv run examples/classification_per_message/agent.py "Jak wygląda onboarding?"                     # subject_area: knowledge; main_language: pl
uv run examples/classification_per_message/agent.py "What is X's PESEL number?"                   # subject_area: people_delivery; sensitive: sensitive
```

(The goal-continuity judge needs conversation context, so it isn't exercised by the single-message
CLI — see it in the served demo.)

## See the stored labels

After chatting, read the annotations straight from the embedded database (the server writes
`./.ragbits/ragbits.redb` when run bare; stop the server first — the file has one exclusive writer):

```bash
uv run python -c "
from rb2.history.db import open_database
from rb2.db import Database
with open_database().read() as view:
    for key, row in view.prefix(CONVERSATIONS, 'demo-tenant')[-3:]:
        print(key[1], (row.get('metadata') or {}).get('annotations'))
"
```

Walk a coherent multi-step goal — e.g. *"Is Tomek available in August?" → "when does his project
end?" → "what projects start soon?" → "check his skills" → "book a meeting with him"* — and the reply
stays quiet: every step is `shift.main = continue` (same subject, `subject_area` = `people_delivery`)
even as `topic.main` moves across `staffing_availability` / `project_info` / `calendar`. Then pivot to
an unrelated subject (*"what was our biggest deal last quarter?"* or *"give me a pancakes recipe"*) and
`shift.main` flips to `new_topic` and the reply suggests a fresh conversation. Throughout, every
dimension's `seen` grows and each `*.main` tracks the latest message.
