# Conversation classifier + write-time annotations

Demonstrates **write-time annotations** across three dimensions, classified over the **whole
conversation** each turn, and surfaced to the UI as a **turn-epilogue card** rendered after the
reply — plus a fresh-conversation suggestion when the topic shifts.

- **`agent.py`** — three small-LLM classifiers over closed label sets:
  - `topic` — the HostApp intent taxonomy, **multi-label** (`output_type=TopicClassification` with an
    explicit `main_topic` + `additional_topics`): a
    conversation can be about several things, so it returns a list (most-dominant first).
  - `language` — `en` / `pl` / `other`, also **multi-label** (`output_type=LanguageClassification`
    with `main_language` + `additional_languages`): conversations code-switch, so a thread can carry
    more than one language.
  - `sensitive` — `sensitive` / `other` (salary, PESEL/NIP, bank, health).

  Each is an `async` classifier (`await agent.run(...)`), so the annotation seam can run it on the
  event loop and abort an in-flight call if the client disconnects. Model defaults to
  `openai:gpt-4o-mini`; override with `PYDANTIC_AI_MODEL`.
- **`server.py`** — serves the agent (a plain acknowledgement — it does no classification itself)
  through the `ragbits` AG-UI stack, registers all three classifiers as write-time `Annotator`s via
  `app.use(annotations(...))`, and wires the follow-up card via `app.set_epilogue(...)`.

## What it demonstrates

**Whole-conversation annotation.** After each turn commits, the server classifies the *entire*
conversation's user messages (not just the latest turn) and merges the labels into
`conversations.metadata.annotations`:

```json
{
  "topic":     {"main": "people_org", "additional": ["project_info"], "seen": ["people_org", "project_info"], "version": "v1", "turn_index": 1},
  "language":  {"main": "pl", "additional": ["en"], "seen": ["en", "pl"], "version": "v1", "turn_index": 1},
  "sensitive": {"main": "sensitive", "additional": [], "seen": ["other", "sensitive"], "version": "v1", "turn_index": 1}
}
```

- Every dimension stores `main` (the primary label) + `additional` (any others this turn).
- `topic` and `language` are **multi-label** — each classifier explicitly picks a `main_*` label and
  `additional_*` (not an ordered list); the single-label `sensitive` dimension leaves `additional` empty.
- `seen` accumulates every label the conversation ever received — sticky, so a thread that touched a
  sensitive topic once stays flagged even after it moves on.
- Only closed-set labels are stored — never the message text.

**The labels render as a card after the reply — via a turn epilogue.** The agent's own reply is just
a short acknowledgement; the labels aren't baked into its text. Instead, once the turn commits, the
after-phase annotation runs **once** and its result is both stored *and* handed to the registered
epilogue producers, which emit follow-up AG-UI events appended to the same response:

- `annotations_card` (built into `rb2.serve`) emits a `ragbits.annotations` custom event that
  the frontend renders as a labels card below the message.
- `topic_shift_notice` (in `server.py`) compares this turn's `topic` to the one stored *before* the
  turn (`Epilogue.previous_annotations`) and, on a genuine shift, emits a "start a fresh
  conversation" suggestion — deterministically, never on turn 1.

So classification happens exactly **once per turn** (no pre-response call, no memo cache), and it's
cancellable: a client disconnect aborts the in-flight classify. The card is emitted live and is not
part of the persisted turn, so it does not reappear on history reload — but the labels themselves
live in `metadata.annotations` (below).

## Run it

```bash
mise r examples:classification
```

Starts the AG-UI server (`server.py`) and the chat frontend together at http://localhost:5173.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=...` + that provider's key). No database service is needed:
history persists to an embedded database file created on first run. A repo-root `.env` is picked up automatically.

### Standalone classifiers (no server, no database)

`agent.py` carries its own [PEP 723](https://peps.python.org/pep-0723/) dependency block and prints
the topic (main + additional), language (main + additional), and sensitivity for a message:

```bash
uv run examples/classification/agent.py "Find an available MLE and draft their CV"   # main_topic: staffing_availability; additional_topics: [content_generation]
uv run examples/classification/agent.py "Jak wygląda onboarding?"                     # main_language: pl
uv run examples/classification/agent.py "What is X's PESEL number?"                   # sensitive: sensitive
```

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

Send messages that switch topic and language across turns: `topic.main`/`topic.additional` reflect the whole thread,
every dimension's `seen` grows, and the reply suggests a fresh conversation on the turn the subject
changes.
