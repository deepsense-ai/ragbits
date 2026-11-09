# `ragbits` — conversation history + unified AG-UI serving layer (ragbits v2 PoC)

One package, two subpackages sharing a single persistence layer — an embedded redb database file
per agent server, accessed through the `rb2-db` wheel (see [ADR 0014](../../docs.old/adr/0014-storage-is-an-embedded-redb-file-per-agent-server.md)):

- **`rb2.history`** — wraps three agent SDKs (OpenAI Agents SDK, Claude Agent SDK, Pydantic AI)
  and persists every SDK's native message format losslessly into one shared hybrid schema.
- **`rb2.serve`** — a FastAPI app that exposes Pydantic AI / Claude Agent SDK agents behind one
  AG-UI API and the same ragbits frontend, with server-side conversation history built on
  `rb2.history`.

## `rb2.history` — multi-SDK conversation-history PoC

A prototype of the framework's history layer. It wraps three agent SDKs and persists every SDK's
**native message format losslessly into one shared hybrid `core/messages` table**: the small common
slice (tenant, conversation, role, provider, model, text) lives in typed fields, the full native
payload in a `native` source-of-truth dict, and SDK-specific denormalisations in an `extras` dict. A
small per-SDK **codec** (pure Python) does the mapping at write time, so **adding an SDK is a
schema-free change**. One `core/turns` table holds per-run usage (failed runs included),
`core/llm_calls` the per-model-call grain. Assumption: **one SDK per project**, but everything is
queryable uniformly.

Storage is one embedded redb file per agent server (`$RAGBITS_STATE_DIR/ragbits.redb` when launched,
`RAGBITS_DB_PATH` to override, `./.ragbits/ragbits.redb` for bare dev runs), opened through `rb2.db`
(the PyO3 binding + Python layer: `Database`/`ReadView`/`WriteView`, module-namespaced
`<module>/<table>` tables, write-own/read-all). Multimodal bytes go to `core/blobs`,
content-addressed by sha256 per tenant; no object-store backend sits behind it, and tiering the
bytes to a bucket is not built ([where next](../../docs.old/concepts/where-next.md)).

### Design under test

```
                        agent turn
   ┌───────────────┐   ┌───────────────┐   ┌───────────────┐
   │ OpenAI Agents │   │  Claude Agent │   │  Pydantic AI  │      runners/  (call the SDK)
   └──────┬────────┘   └──────┬────────┘   └──────┬────────┘
          │ native items      │ native msgs       │ native ModelMessages
   ┌──────▼────────┐   ┌──────▼────────┐   ┌──────▼────────┐
   │ openai codec  │   │ claude codec  │   │ pydantic codec│      stores/   (per-SDK codec:
   └──────┬────────┘   └──────┬────────┘   └──────┬────────┘       native dict → row dict)
          └───────────────────┴───────────────────┘
                              │  HistoryStore (one shared write path)
              ┌───────────────▼───────────────────────────┐
              │ messages  (common typed fields + native   │      tables.py
              │            dict + extras dict, sdk tag)   │      (the core module's table
              │ turns     (per-run usage, incl. failures) │      registry — schema applied
              │ llm_calls (per-model-call usage)          │      automatically at boot)
              │ × model_pricing                           │
              └───────────────┬───────────────────────────┘
                    ┌─────────▼───────────────┐
                    │ usage / transcript /     │                  (Python rollups over one
                    │ usage-by-conversation /  │                  read snapshot — the
                    │ conversation-stats /     │                  stable read API)
                    │ cost                     │                  → aggregate.py report
                    └──────────────────────────┘
```

Why store native rather than fully normalise: each SDK keeps evolving its own message shape, and the
`native` dict is a lossless source of truth we can replay to continue a conversation. The
codecs own the (small, stable) normalisation at write time — and because `native` never loses
anything, a codec bug or a missing field is recoverable by a backfill pass re-deriving the field
from `native`, never by re-ingesting.

**The extension contract** is therefore Python-only: to add an SDK, write a codec
(`message_row(native) -> row dict`) + a thin `HistoryStore` subclass with the `sdk` name, an
integration adapter with an `llm_calls` extractor — and nothing else. No schema migration, no
rollup edits, no constraints to grow (the `sdk` fields are deliberately unconstrained strings).

### Layout

| Path | What |
|------|------|
| `history/config.py` | env loading, tenant + model defaults |
| `history/db.py` | resolves the database file path (`RAGBITS_DB_PATH` / `$RAGBITS_STATE_DIR/ragbits.redb` / `./.ragbits/ragbits.redb`) and opens the one process-wide `rb2.db.Database` handle |
| `history/blobs.py` | `BlobStore` / `StreamingBlobStore` protocols; `RecordBlobStore` (`core/blobs`, content-addressed per tenant, insert-only; `RedbBlobStore` is its retired name) |
| `history/tables.py` | the core module's table registry — every `core/*` table, its key shape, and the versioned schema (applied automatically at boot via `rb2.db.apply_schemas`) |
| `history/stores/` | `base.py` = the single `HistoryStore` (all writes) + per-SDK codec modules — **pure storage code, imports no SDK** (fast + testable) |
| `history/runners/` | shared runner bits (SDK version stamping, error summaries) used by the serve-path adapters |
| `history/aggregate.py` | token-usage + cost report — Python rollups over one read snapshot |
| `history_cli.py` | `python -m rb2.history` CLI: `init-db`, `report`, `purge` |

### Write-path guarantees

- **Tenant scoping.** `conversations` is keyed `(tenant_id, conversation_id)` and blobs `(tenant_id, sha256)`:
  two tenants can reuse the same conversation id (or upload the same bytes) without ever sharing a row.
- **Atomicity + serialisation.** Every runner persists a turn inside `store.turn(...)` — one redb write
  transaction (messages + per-turn usage + per-call usage + session id commit together; a crash
  mid-persist leaves no half-turn). redb has a single exclusive writer, so concurrent turns of the same
  conversation serialise and the last-key+1 seq/turn_index allocation is race-free — no row locks needed.
- **Idempotency.** Message inserts dedup on the SDK's native id (`native_id` = OpenAI item id / Claude
  message uuid / Pydantic AI `provider_response_id`) via a per-conversation native-id index checked
  inside the write transaction, so a retried persist or a double `record()` never double-counts.
  Skipped duplicates leave gaps in `seq` (which only orders).
- **Failed turns are data.** If the SDK call raises, the runner still records a usage row with
  `status='error'` + the exception summary + wall-clock latency (best-effort — it never masks the SDK
  error), and marks the conversation `status='error'`. No messages are written, so a retry replays
  unchanged history. The usage / usage-by-conversation / conversation-stats rollups in
  `aggregate.py` expose `status`/`failed_turns`.
- **Versioned payloads.** Every message row carries `sdk_version` — the `native` payload shape is
  only replayable with a matching parser, so each row records which SDK version wrote it.

### Per-model-call usage & cost

Besides the per-turn `turns` rows, every runner writes one `llm_calls` row per **model call**
(`result.raw_responses` for OpenAI Agents, per-`ModelResponse` usage for Pydantic AI, the per-model
`ResultMessage.model_usage` breakdown for Claude — that SDK aggregates per (turn, model), its finest
grain). Numbers are normalised to **billing semantics** at write time: `input_tokens` excludes cache
reads (providers that report cached reads as a subset of input get them subtracted), `cached_tokens` =
cache-read input, `cache_write_tokens` = cache-creation input.

`model_pricing` holds USD/MTok rates versioned by `effective_from` (seeded with the demo models' list
prices), and the cost rollup prices each call against the newest rate not newer than the call. A model without
a pricing row shows `cost_usd = NULL` — visibly unpriced rather than silently $0. `python -m rb2.history
report` prints the per-model cost rollup.

### Per-SDK notes (verified against installed versions)

- **OpenAI Agents SDK** (`openai-agents`): history = OpenAI Responses *input-item* dicts; usage is
  per-turn (`result.context_wrapper.usage`); continuation feeds the stored item list back into
  `Runner.run`. Model isn't on responses, so it is captured from the agent.
- **Claude Agent SDK** (`claude-agent-sdk`): async `query()` spawns the `claude` CLI; messages are
  serialized with `dataclasses.asdict`; the per-turn `ResultMessage` carries authoritative usage **and
  cost**. Continuation is by session id (`options.resume`), stored on the conversation row — not by
  replaying a history list. (The serve layer upgrades this to a durable embedded `SessionStore`.)
- **Pydantic AI** (`pydantic-ai`): `ModelMessage`s via `to_jsonable_python` / `ModelMessagesTypeAdapter`;
  usage from `res.usage`; continuation via `message_history=` (portable across a provider switch).

### Multimodality

Bytes never go inline in the log. Each runner replaces image/file bytes with a content-addressed
`blob://<sha256>` reference (dedup for free) and stores the bytes via `BlobStore`; they are rehydrated
right before a model call. `RecordBlobStore` is the one implementation of the core `BlobStore`
seam — it stores blobs in the record backend, whichever one that is, and was called
`RedbBlobStore` before [ADR 0127](../../docs.old/adr/0127-the-host-owns-persistence-and-a-conversation-session-scopes-the-runtime.md);
the old name still imports and warns. No second backing store is built. Behind the host, a
conversation's files are reached through `rb2.host.files` and the session's `files.*`
operations, in chunks, and a runtime never learns where the bytes are.

### Identity & per-conversation stats

`conversations` carries the identity/context of a chat: `user_id` (who drove it — an opaque id, no FK, so
the history schema stays self-contained and PII/retention decisions stay open), `agent_id` (the entry
agent), `status` (`active`/`completed`/`error`/`abandoned`), and a free-form `metadata` dict. Pass them to
any runner's `ask(..., user_id=, agent_id=, metadata=)`; mark lifecycle with `store.set_status(...)`.

For **multi-agent / sub-agent** work, `agent_id` is *also* on every `messages` row (and in
the transcript rollup), recording which agent produced each step — so a handoff (triage → billing → refund) is
attributable message-by-message, not just per conversation. For OpenAI Agents SDK it is captured live from
`RunItem.agent` (the SDK agent is named after the logical `agent_id`, so both levels line up, and handoff
targets show through); Pydantic AI / Claude Agent SDK tag the turn's agent (Claude sub-agents additionally
link via `extras["parent_tool_use_id"]`).

Statistics follow the same derive-vs-store split as the rest of the design:

- **Derived (no write-time work):** duration, message count, turn count, token totals — all computed by the
  conversation-stats rollup in `aggregate.py` (message + usage counts aggregated over one read
  snapshot, then joined to `conversations`, so message and usage rows don't fan out).
- **Captured at write time (a rollup can't reconstruct these after the fact):** `tool_calls` and
  `latency_ms` per turn, written into the `turns` table by the runner and surfaced in the usage rollup.
  (`tool_calls` counts function-call items / `ToolUseBlock`s / `res.usage.tool_calls`; `latency_ms` is
  wall-clock measured around the SDK call.)

The conversation-stats rollup then answers "who talked, how long, how many messages/turns, was a tool used and how
often, how many tokens" — per conversation, across every SDK. See it in `python -m rb2.history report`.

### Running it

```bash
# 1. deps
uv sync

# 2. credentials — the runners read these from the environment
export OPENAI_API_KEY=...            # OpenAI Agents SDK
export ANTHROPIC_API_KEY=...         # Claude Agent SDK + Pydantic-on-Anthropic
#   Claude Agent SDK also needs the `claude` CLI on PATH.

# 3. schema + report — no database service: the embedded file is created on first open
uv run python -m rb2.history init-db     # create/upgrade the core schema (also applied at server boot)
uv run python -m rb2.history report      # print the aggregated token report
```

The database file lands at `./.ragbits/ragbits.redb` for bare runs (`RAGBITS_DB_PATH` /
`$RAGBITS_STATE_DIR` override — see `history/db.py`). Anything whose prerequisites are missing
(a key, the `claude` CLI) is skipped, not fatal.

#### Programmatic use

```python
from rb2.history.db import open_database
from rb2.history.stores import OpenAIAgentsStore

db = open_database()  # the embedded redb file; created on first open
store = OpenAIAgentsStore(db)
```

> **PoC vs framework.** In this PoC the `runners/` both *build* and *run* the agent — that is demo
> scaffolding so the whole thing is runnable end-to-end. As a real framework the flow inverts to
> **"bring your own agent"**: the consumer keeps their agent and only plugs persistence in. See
> *Roadmap → framework integration* below. The reusable core (`stores/`, `db.py`, `blobs.py`,
> `tables.py`, `aggregate.py`) and the extraction logic are the parts that carry over unchanged.

### Roadmap / next steps

1. **Framework integration ("bring your own agent")** — the main step to go from PoC to product. The
   consumer does `pip install` — storage is the embedded database file the server creates on first
   run, nothing to point at — and plugs persistence into each SDK's *native* extension point instead
   of us running the agent:
   - **OpenAI Agents SDK** → a `Session` implementation: `Runner.run(their_agent, …, session=RagbitsSession(…))`
     (history auto-persists/auto-loads; usage + `agent_id` via a `RunHooks`/wrapper, `agent_id` from `RunItem.agent`).
   - **Claude Agent SDK** → a `SessionStore` (`ClaudeAgentOptions.session_store=…`) plus a pass-through
     around `query()` that captures the `ResultMessage` usage/cost.
   - **Pydantic AI** → a thin `run()` wrapper (loads `message_history=`, persists `new_messages()` + `res.usage`).
   - **Universal fallback** → `record(result, …)`: run the agent however you like, hand us the SDK result.

   Only the *entry layer* flips (from "we call the SDK" to "the SDK calls us"); everything under `stores/`
   and the rollups stays as-is.
2. **Adding new SDKs (the extension contract)** — designed to grow past three SDKs (LangChain, Google
   ADK, Vercel AI SDK, a bespoke agent…) with **zero schema changes** since the single-table
   consolidation. Each addition is: a codec module (`message_row(native) -> row dict` + a thin
   `HistoryStore` subclass naming the `sdk`) and an integration adapter with an `llm_calls` extractor.
   Tables, rollups, report and metrics keep working untouched. Next: formalise the codec as a typed
   `Protocol` so an incomplete codec fails type-checking rather than review.
3. **Metrics & UI layer** — today metrics are read-time Python rollups (`aggregate.py` / `report`).
   Product shape: a metrics API + web UI (the CLI that "builds the UI"), time-series rollups (per
   day / user / agent / model), cost dashboards, and optional OpenTelemetry / Prometheus export. Decide
   read-time rollups vs materialised rollups vs a dedicated metrics store as volume grows.
4. **Cost / pricing** — the mechanics exist (`llm_calls` × `model_pricing` → the cost rollup, per-model
   cost in the report); what's missing is a real pricing *source*: today the table is hand-seeded with
   the demo models' list prices. Next: a maintained price feed / config, and currency & discount handling.
5. **Per-agent token attribution** — usage is now stored per model call (`llm_calls`), which is the right
   grain for this, and the table already carries an `agent_id` column — but the runners don't map calls to
   the producing agent yet (SDKs don't expose it directly). Next: correlate `RunItem.agent` spans with
   `raw_responses` order for OpenAI Agents.
6. **Deployment** — the Cloud SQL plans this section used to carry are superseded by the embedded
   model ([ADR 0014](../../docs.old/adr/0014-storage-is-an-embedded-redb-file-per-agent-server.md)): one server process per database file, the launcher exports the state dir,
   backup = copy the file while the server is down. What remains cloud-shaped: API keys → Secret
   Manager (not env); metrics API/UI as a separate service; access via least-privilege service
   accounts. Tiering blobs to a bucket is direction, not a decision taken here — it is recorded in
   [where next](../../docs.old/concepts/where-next.md).
7. **Security** — secrets in a secret manager (never in the database file / log); tenant isolation is
   enforced in the store layer (every key leads with `tenant_id`) — plus OS-level file permissions on
   the state dir; PII handling (we store full transcripts, so hash / pseudonymise `user_id` and redact
   sensitive content); encryption at rest via disk/filesystem encryption (redb does not encrypt);
   retention + GDPR ("delete a user's / tenant's data"); read/write audit.
8. **Thinking** — stored verbatim in `native`, not specially modelled (known provider friction).
9. **Scale & ops** — `messages` is append-only and grows fast: retention, key-layout tuning to real
   query patterns, and materialising the conversation-stats rollup (or a write-time stats table)
   instead of computing on read. The single-file model also sets the scale ceiling: one exclusive
   writer per file, one server process per file — sharding means more servers, not a bigger database.

### Retention & data lifecycle

The framework ships the **mechanism**; the **policy belongs to the consumer**. Nothing ever
expires by default — as a library we cannot know whose data we store or under which rules, so
every TTL is opt-in and measured from the conversation's **last activity** (`updated_at`), never
from creation.

Data ages in independent classes:

| class | tables | effect of purging |
|-------|--------|-------------------|
| replay | `agui_events` (+ the PoC path's `messages`), clears `conversations.title` | conversation no longer replayable in the sidebar; the title goes too, since it is derived from the user's opening message |
| memory | `memory_journal` + the mirrored `claude_sessions` + the session pointer on the conversation row | conversation no longer resumable, still viewable |
| superseded journal rows | the `memory_journal` rows behind the K-th newest checkpoint | conversation stays resumable and loads byte-identical memory; what goes is rewind depth, permanently (ADR 0109) |
| usage  | `turns`, `llm_calls` | **exempt from retention** (decided 2026-07-06): billing/audit data is kept; the `conversations` row also always stays, so the conversation-stats rollup keeps working over purged conversations |

Apply a policy with the CLI — schedule it yourself (cron / k8s CronJob); the framework never runs
background sweeps in your process:

```bash
uv run python -m rb2.history purge --replay-ttl-days 90 --memory-idle-days 30 --dry-run
uv run python -m rb2.history purge --replay-ttl-days 90 --memory-idle-days 30   # for real

# keep the conversations resumable, drop only the journal rows no read folds any more —
# --journal-keep-checkpoints K (default 1) is how much rewind depth survives
uv run python -m rb2.history purge --journal-idle-days 30 --journal-keep-checkpoints 3
```

`--dry-run` first, always: it reports how many conversations each class would touch. Each
conversation is purged in one transaction under the same row lock the write path takes, so a purge
never interleaves with a concurrent turn. Programmatic use: `rb2.history.retention`
(`RetentionPolicy`, `purge`, `purge_conversation_data`).

**With an aggregate configured** (`RAGBITS_AGGREGATE_URL`, ADR 0031) the aggregate is the system of
record and keeps its own retention, so a `purge` on the instance is **eviction** (ADR 0033): the
journal is off, nothing replicates, only the replay class goes, and a conversation goes only once
every envelope of it has been acknowledged by the aggregate (ADR 0027 — a local miss must mean the
aggregate has it complete). `--memory-idle-days` is refused then: the memory journal numbers from
the local head, so evicting it would restart numbering under the aggregate's rows. The same
eviction runs in-process when `RAGBITS_EVICTION_IDLE_DAYS` is set (`rb2.history.eviction`), every
`RAGBITS_EVICTION_SWEEP_INTERVAL_S` (300 s) — that env is the knob trading instance disk for
dependence on the aggregate; unset, the instance never evicts.

Decisions taken with this design (2026-07-06, task 0006) and the open ends:

- **Usage/billing rows are exempt** from retention (see table above) — deliberate, not an omission.
- **Agent memory is journaled, not snapshotted**: snapshot-shaped SDKs' memory lands in
  `memory_journal` as per-turn deltas (full-state checkpoints only on compaction or a rewritten
  history), so the old O(turns²) write amplification of whole-blob snapshots is gone by
  construction. Rows behind the newest checkpoint are deliberately kept — they are the
  rewind/audit trail — and go only when an operator asks, through `--journal-idle-days`
  (ADR 0109); under an aggregate that is refused, because the local-first read would supplement
  them straight back.
- **Archive-before-purge (planned, not implemented):** an optional `archive_to=` destination that
  dumps a conversation (event log + metadata, one JSONL per conversation) to blob storage before
  deleting it from the database file — turning "delete" into "move to cold storage". Deferred until
  someone needs it; the purge engine is the hook point.
- **Blob tiering is not built:** the blob store as built is `core/blobs` — content-addressed by
  sha256 per tenant (`RecordBlobStore`, insert-only, get-before-put). No object-store backend sits
  behind it; tiering the bytes to a bucket is direction, not a decision
  ([ADR 0011](../../docs.old/adr/0011-artifacts-and-blobs.md)), and it is recorded in
  [where next](../../docs.old/concepts/where-next.md).
- **Per-conversation erasure is implemented** (`erase_conversation` +
  `DELETE /api/conversations?conversation_id=…`): everything retention spares goes too — annotations, the
  attachment blobs the transcript references (shared uploads survive via the
  content-addressing guard), every identifying field of the registry row, and
  the usage rows per consumer policy (`erase_usage=` on `build_fastapi_app`). The registry row
  itself stays behind as a `status='deleted'` **gravestone**: a run that was already streaming
  when the DELETE landed would otherwise recreate the conversation when it persists afterwards —
  the gravestone makes the late persist a no-op (its Claude session rows included) and the
  erased id permanently dead. Authorization is the principal's tenant scope — someone else's
  conversation id is a 404, the same as a wrong id. The delete UI (sidebar/embedded) is the
  follow-up.
- **A manual rename shares the fate of the conversation's content**: `rename_conversation`
  (`PATCH /api/conversations` with the id in the body) writes directly to `conversations.title`, and a replay purge
  clears that column unconditionally (see the table above) — a user-set title dies with the purge
  exactly like the auto-generated one, and the next turn's auto-title (if any) replaces it.
  Accepted: under realistic retention policies the conversation's content is already gone by the
  time its title would need special-casing. A rename of an erased conversation's gravestone is
  refused the same way every other access is — 404.
- **Erased conversations' billing rows are consumer policy**: `erase_usage="tombstone"` (default)
  re-keys `turns`/`llm_calls` to an anonymous, non-derivable `deleted:…` marker and scrubs them
  down to pure billing — `error` (exception strings can quote content), `raw` payloads,
  `provider_response_id` (correlates with the provider's own logs), `agent_id` and
  `turns.actor_user_id` (names whoever drove the turn) are nulled; tokens, model, provider and
  timestamps survive, so per-tenant cost sums stay stable and auditable while nothing links the
  rows to a person, a topic, the erased conversation or an external trace; `erase_usage="delete"`
  drops them outright (the right choice for deployments whose usage analytics live in an external
  observability stack). Switching is a one-line policy change. The accepted cost: **per-writer cost
  attribution on a shared conversation does not survive its erasure** — only the tenant total does.
- **Anonymization is deferred short-term, deliberately** — until the final metrics set is fixed
  (in flight), because anonymization is always a trade-off between what analysis keeps and what
  gets masked; designing it before the metrics are known means guessing. Interim controls until
  then: opt-in retention TTLs on content and the erasure work above. Note that masking `user_id`
  is pseudonymization, not anonymization (conversation content itself can identify people — both
  the asker and, in HR-style deployments, the employees *mentioned* in transcripts).
- **Metrics read counters and metadata, never transcript content.** All stats/cost views compute
  from `conversations`/`turns`/`llm_calls`, so content classes can be purged or anonymized without
  breaking a single metric. Content-derived analytics ("what do people ask about") should be done
  as **write-time classification** — a coarse topic label stored in `conversations.metadata` at
  persist time — so the label survives content purges and raw transcripts never need to be kept
  for analytics. A sensitive-topic label (e.g. compensation) can also drive a shorter TTL.
- **Redaction granularity is the whole conversation (per class), not single messages.** Agent
  memory is deliberately opaque (a serialized SDK blob / pass-through session entries — see the
  two-histories ADR), so "mask one word in turn 14" would mean rewriting payloads the SDKs own.
  The supported operation is "forget this conversation's content classes", which the purge engine
  provides. Anything finer belongs at the source (agent/tool-level access control), not in the
  history layer.

### Tests

`tests/test_history_helpers.py` (pure logic incl. the codecs' extraction, always runs) and
`tests/test_history_stores.py` (DB round-trips + rollups + write-path guarantees: tenant scoping, blob
isolation, idempotent appends, turn atomicity, error turns, cost math, the single-table sdk
discriminator; runs against a temp database file — no services, no skips). Concurrency and
lifecycle: `tests/test_history_concurrency.py` (two clients driving one conversation: lock-serialised
seq/turn_index, retry dedup, lock-free `claude_sessions` dedup) and `tests/test_history_retention.py`
(class-scoped purges, TTLs from last activity, dry-run, shared-blob guard, tenant scoping).

## `rb2.serve` — unified AG-UI serving layer

One FastAPI app that exposes agents written with **either Pydantic AI or the Claude Agent SDK**
behind the **same API and the same ragbits frontend**, with server-side conversation history.
It joins the repo's two strands: the AG-UI protocol demo (`server/` mock + `channels/web/`) and the
persistence layer (`rb2.history`, this same package).

### Design

```
                POST /agui (RunAgentInput)          GET /api/conversations[/replay?id]
   frontend ──────────────────────────────► app ◄──────────────────────────── history replay
                                             │
                             adapter seam (agents/base.py)
                              (RunAgentInput, memory) → AG-UI events + new memory
                    ┌────────────────────────┴───────────────────────┐
          rb2-adapters-pydantic                        rb2-adapters-claude
          Pydantic/FunctionAgentAdapter                     ClaudeAgentAdapter
          pydantic_ai.ui.ag_ui event translation            query() + mapper.py
          memory = ModelMessages deltas in                  memory = session transcript in the
          memory_journal (entry per turn)                   embedded db (SessionStore mirror,
                                                            claude_sessions + resume id)
                    └────────────────────────┬───────────────────────┘
                              one persistence path per turn (one tx):
                    agui_events  +  turns / llm_calls  +  memory  +  title/status
```

Two records per conversation — see [ADR 0002](../../docs.old/adr/0002-two-histories-per-conversation.md):

- **`agui_events`** — every AG-UI event streamed to the client (wire format), plus a log-only
  `ragbits.user_message` CUSTOM event per turn. This is what the user saw; the
  `/api/conversations/replay?conversation_id=…` endpoint replays it turn-grouped.
- **agent-native memory** — opaque, per SDK: snapshot-shaped SDKs (Pydantic AI, OpenAI Agents)
  journal per-turn `ModelMessage`/input-item deltas into `memory_journal` and materialize the
  full history back on load; the Claude Agent SDK resumes by session id with the transcript mirrored
  to `core/claude_sessions` in the embedded database (`session_store.py`), so resume is durable and
  machine-independent (verified: resume works with the local CLI session file deleted).

The serve path deliberately writes **no** per-message `messages` rows; usage still lands in the
shared `turns`/`llm_calls` tables, so `python -m rb2.history report` covers served conversations too.

### Endpoints

| Endpoint | What |
|---|---|
| `POST /agui` | AG-UI run: `RunAgentInput` in, SSE `ag_ui` events out; everything recorded |
| `GET /api/config` | UI boot config (`conversation_history: true`) |
| `GET /api/conversations` | tenant's conversations, latest activity first |
| `GET /api/conversations/replay?conversation_id=…` | turn-grouped AG-UI event replay (`{turns: [{user, events}]}`) + the ratings on its messages |
| `GET /api/conversations/activity?conversation_id=…` | when one conversation last changed (`{conversation_id, updated_at}`), cheap enough to poll; same reach as replay |
| `GET /api/conversations/usage?conversation_id=…` | every billed model call of one conversation, grouped by turn, with each call's `purpose` (`null` for the agent's own run) and the turn's prompt; same reach as replay |
| `PATCH /api/conversations` | rename one conversation (`{conversation_id, title}`) |
| `DELETE /api/conversations?conversation_id=…` | erase one conversation completely |
| `POST /api/feedback` | rate one assistant message; idempotent upsert. Sending `category`/`comment` writes them (null clears); omitting them keeps the note already stored |
| `DELETE /api/feedback` | un-rate a message (`?conversation_id=…&message_id=…`); idempotent |
| `POST /api/bug-reports` | file a bug report — `conversation_id` optional, rate-limited per user |
| `GET /health` | liveness |

#### Your own endpoints

An app that needs a route of its own — a webhook, an export, an ops status page — mounts a plain
FastAPI `APIRouter` alongside the table above ([ADR 0019](../../docs.old/adr/0019-custom-endpoints-are-an-application-owned-apirouter.md)):

```python
from fastapi import APIRouter, Depends
from rb2.serve.identity import Principal, get_principal

router = APIRouter(prefix="/api/reports")


@router.get("/mine")
async def mine(principal: Principal = Depends(get_principal)) -> dict:
    return {"tenant": principal.tenant_key}


app.use_router(router)
```

Ragbits does not alter the router's dependencies. Depend on `get_principal` on every endpoint that
requires the same identity resolution as the built-in routes, or put it in the `APIRouter`'s own
router-level dependencies. Identity establishes *who* is calling; scoping queries to
`principal.tenant_key` is still the application's responsibility. Routers mount after the built-ins,
and a route one of them would shadow is refused at build time rather than silently never firing.

Agent selection: a new conversation uses `forwardedProps.agent`, the `AGUI_AGENT` env default, or —
when the app registered agents in code — the first registration; an existing conversation is pinned
to the agent that started it (memory is not portable across SDKs).

### Registering your own agent (`init_agent`)

Applications bring their own agents in code; the framework-specific translation lives in separate
adapter distributions (`rb2-adapters-pydantic`, `rb2-adapters-claude`), so this core
package never imports an SDK:

```python
import rb2.serve as serve


@ragbits.init_agent(name="flight_search")  # framework="pydantic_ai" is the default
async def flight_search(user_input, agui_history, agent_history, user_context, settings):
    async with my_agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:  # native Pydantic AI events out;
            yield event  # the adapter package maps them to AG-UI


ragbits.run()  # uvicorn on AGUI_HOST/AGUI_PORT
```

The function receives the turn's `user_input`, the frontend's replayed `agui_history`, the
conversation's framework-native `agent_history` (restored from the embedded database, `[]` on turn one), the
`user_context` (tenant/conversation/run ids + `forwardedProps`), and the UI's `settings`. Memory,
usage and the AG-UI event log are captured and persisted by the serving layer — see
`examples/pydantic_travel/server.py` for the complete flow.

### Run

```bash
uv sync                                   # storage is an embedded file; schema auto-applies on server start
export OPENAI_API_KEY=...                 # the demo Pydantic AI agent (openai:gpt-4o-mini)
# Claude adapter: needs the `claude` CLI on PATH (+ its auth or ANTHROPIC_API_KEY)
uv run python -m rb2.serve                    # http://127.0.0.1:8100 (AGUI_HOST/AGUI_PORT to override)
```

Point the ragbits frontend at it (same single backend as the `examples/agui-components` mock):
`VITE_API_URL=http://127.0.0.1:8100`, `VITE_AGUI_URL=http://127.0.0.1:8100/agui`.

Curl smoke (no UI):

```bash
curl -N -X POST http://127.0.0.1:8100/agui -H 'content-type: application/json' -d '{
  "threadId": "conv-1", "runId": "run-1",
  "messages": [{"id": "u1", "role": "user", "content": "What is the weather in Warsaw?"}],
  "tools": [], "context": [], "state": null, "forwardedProps": {"agent": "pydantic_ai"}}'
curl -sG http://127.0.0.1:8100/api/conversations/replay --data-urlencode 'conversation_id=conv-1' | jq '.turns[0].user, [.turns[0].events[].type]'
```

### Layout

| Path | What |
|---|---|
| `serve/app.py` | FastAPI app: run endpoint (stream + record), history endpoints, config |
| `serve/agents/base.py` | the adapter seam: `TurnContext` + `AgentAdapter` protocol |
| `serve/registration.py` | `init_agent` registry + resolution of framework adapter packages |
| `../rb2-adapters-pydantic/` | Pydantic AI adapters (`rb2.adapters.pydantic`): BYO-`Agent` + `init_agent` functions; blob memory |
| `../rb2-adapters-claude/` | Claude Agent SDK adapter (`rb2.adapters.claude`): `query()`, durable session resume, the Claude-message → AG-UI mapper |
| `serve/store.py` | `AguiStore`: event log + memory refs, on the shared `HistoryStore` write path |
| `serve/session_store.py` | embedded-database-backed Claude `SessionStore` (the history README's roadmap item) |
| `serve/events.py` | wire serialization, `ragbits.*` custom events, run-input reduction |
| `serve/config.py` | `AGUI_AGENT`, `AGUI_HOST`, `AGUI_PORT` (tenant/models from `rb2.history.config`) |

The schema lives with the rest of the core tables in `rb2.history`'s `tables.py` (versioned per
module; applied by `python -m rb2.history init-db` *and* automatically on server startup).

Tests: `tests/test_serve_helpers.py` (pure: mapper + helpers), `tests/test_serve_pydantic_adapter.py`
and `tests/test_serve_init_agent.py` (offline via `TestModel`), `tests/test_serve_store.py` /
`tests/test_serve_api.py` (against a temp database file — no services; the API suite drives the full
pipeline with a stub adapter).

### Context-window autocompact

Unbounded agent memory dies at the model's context ceiling, not in storage (measured —
`benchmarks/memory_snapshot_bench.py`, ADR 0015): every turn re-sends the whole history, so a
long-lived conversation eventually gets rejected by the provider and would stay broken forever.
The adapters rescue that turn **reactively, via each SDK's native mechanism** — no home-grown
summarizer where the SDK ships one:

- **OpenAI Agents**: on the provider's `context_length_exceeded` rejection, the stored input-item
  list is compacted server-side by OpenAI (`responses.compact`) and the run retries once
  (verified live: the compacted list replays, and content from the folded-away turns survives in
  the summary).
- **Pydantic AI**: the SDK ships only the hook, so the summary is a model call — by default the
  served agent's own model (`compaction_model` on `PydanticAgentAdapter` and
  `PydanticFunctionAdapter` overrides), folding old
  history into a running summary in bounded chunks and keeping the recent tail verbatim, aligned
  to a user-turn boundary so no tool exchange is split.
- **Claude Agent SDK**: autocompacts natively; nothing to do.

If content already streamed when the rejection lands (mid-reply), the run is **not** re-run —
the compacted memory is persisted anyway (memory persists even on error turns) and the turn fails
with a user-facing message + `code="context_limit"`, so the user's next message just works. One
rescue per turn; `autocompact=False` opts an adapter out. Function-shaped agents (`init_agent`)
get the memory-only rescue — consumer code is never silently re-run.

### Known limits (PoC)

- Frontend consumption of the history endpoints is not wired yet — the UI still lists conversations
  from IndexedDB; the server-side log is the source a future ChatHistoryPlugin fetch would replay
  through the web channel's fold (`channels/web/packages/agui/src/reducer.ts`).
- Human-in-the-loop confirmations (`ragbits.confirmation_request` round-trip) and file upload are
  not implemented for the real agents.
- One AG-UI event = one `agui_events` row (chatty; batch/compact per turn before production).
- Bug reports land in a queryable table; routing them onward to an issue tracker is not implemented
  (`bug_reports.external_ref` is reserved for it).
