/**
 * AG-UI protocol event types, as they appear on the wire.
 *
 * These mirror `ag-ui-protocol` 0.1.x (the Python package the demo server pins) /
 * `@ag-ui/core`: SCREAMING_SNAKE `type` discriminators and camelCase payload fields.
 * We define them locally instead of depending on `@ag-ui/core` so the frontend owns
 * its vocabulary — including the legacy `THINKING_*` aliases and the `ragbits.*`
 * CUSTOM payload contracts — and carries no transport/runtime dependency.
 */

/** Fields every AG-UI event may carry. */
export interface BaseAguiEvent {
    type: string
    timestamp?: number
    rawEvent?: unknown
}

// ---------------------------------------------------------------------------
// Lifecycle
// ---------------------------------------------------------------------------

export interface RunStartedEvent extends BaseAguiEvent {
    type: 'RUN_STARTED'
    threadId?: string
    runId?: string
}

/** An interrupt reported in a RUN_FINISHED outcome (confirmation, escalation, …). */
export interface RunInterrupt {
    id?: string
    reason?: string
    message?: string
    toolCallId?: string
    metadata?: Record<string, unknown>
}

export interface RunFinishedEvent extends BaseAguiEvent {
    type: 'RUN_FINISHED'
    threadId?: string
    runId?: string
    result?: unknown
    outcome?: {
        type?: string
        interrupts?: RunInterrupt[]
    } | null
}

export interface RunErrorEvent extends BaseAguiEvent {
    type: 'RUN_ERROR'
    message?: string
    code?: string
}

export interface StepStartedEvent extends BaseAguiEvent {
    type: 'STEP_STARTED'
    stepName?: string
}

export interface StepFinishedEvent extends BaseAguiEvent {
    type: 'STEP_FINISHED'
    stepName?: string
}

// ---------------------------------------------------------------------------
// Text messages
// ---------------------------------------------------------------------------

export interface TextMessageStartEvent extends BaseAguiEvent {
    type: 'TEXT_MESSAGE_START'
    messageId?: string
    role?: string
}

export interface TextMessageContentEvent extends BaseAguiEvent {
    type: 'TEXT_MESSAGE_CONTENT'
    messageId?: string
    delta?: string
}

export interface TextMessageEndEvent extends BaseAguiEvent {
    type: 'TEXT_MESSAGE_END'
    messageId?: string
}

/** Self-contained text chunk (start/content collapsed into one event). */
export interface TextMessageChunkEvent extends BaseAguiEvent {
    type: 'TEXT_MESSAGE_CHUNK'
    messageId?: string
    role?: string
    delta?: string
}

// ---------------------------------------------------------------------------
// Reasoning (THINKING_* are the legacy aliases for the same concept)
// ---------------------------------------------------------------------------

export interface ReasoningStartEvent extends BaseAguiEvent {
    type: 'REASONING_START'
    messageId?: string
}

export interface ReasoningEndEvent extends BaseAguiEvent {
    type: 'REASONING_END'
    messageId?: string
}

export interface ReasoningMessageStartEvent extends BaseAguiEvent {
    type: 'REASONING_MESSAGE_START'
    messageId?: string
    role?: string
}

export interface ReasoningMessageContentEvent extends BaseAguiEvent {
    type: 'REASONING_MESSAGE_CONTENT'
    messageId?: string
    delta?: string
}

export interface ReasoningMessageEndEvent extends BaseAguiEvent {
    type: 'REASONING_MESSAGE_END'
    messageId?: string
}

export interface ThinkingStartEvent extends BaseAguiEvent {
    type: 'THINKING_START'
    title?: string
}

export interface ThinkingEndEvent extends BaseAguiEvent {
    type: 'THINKING_END'
}

export interface ThinkingTextMessageStartEvent extends BaseAguiEvent {
    type: 'THINKING_TEXT_MESSAGE_START'
}

export interface ThinkingTextMessageContentEvent extends BaseAguiEvent {
    type: 'THINKING_TEXT_MESSAGE_CONTENT'
    delta?: string
}

export interface ThinkingTextMessageEndEvent extends BaseAguiEvent {
    type: 'THINKING_TEXT_MESSAGE_END'
}

// ---------------------------------------------------------------------------
// Tool calls
// ---------------------------------------------------------------------------

export interface ToolCallStartEvent extends BaseAguiEvent {
    type: 'TOOL_CALL_START'
    toolCallId?: string
    toolCallName?: string
    parentMessageId?: string
}

export interface ToolCallArgsEvent extends BaseAguiEvent {
    type: 'TOOL_CALL_ARGS'
    toolCallId?: string
    delta?: string
}

export interface ToolCallEndEvent extends BaseAguiEvent {
    type: 'TOOL_CALL_END'
    toolCallId?: string
}

export interface ToolCallResultEvent extends BaseAguiEvent {
    type: 'TOOL_CALL_RESULT'
    messageId?: string
    toolCallId?: string
    content?: string
    role?: string
}

// ---------------------------------------------------------------------------
// Activity, state, messages, raw
// ---------------------------------------------------------------------------

/** A task inside an ACTIVITY_SNAPSHOT with activityType "PLAN". */
export interface PlanTask {
    id?: string
    description?: string
    status?: string
    order?: number
    dependencies?: string[]
}

/**
 * One subagent inside an ACTIVITY_SNAPSHOT with activityType "SUBAGENTS" (content
 * `{ subagents: SubagentRow[] }`): a fan-out's live progress card. `status` shares the
 * PlanTask glyph vocabulary (pending | in_progress | completed | failed); `summary` is the
 * one-line row text and `detail` the structured findings shown when the row is expanded.
 */
export interface SubagentRow {
    id?: string
    label?: string
    status?: string
    summary?: string | null
    detail?: {
        praise?: string[]
        complaints?: string[]
        sources?: string[]
        [key: string]: unknown
    } | null
}

export interface ActivitySnapshotEvent extends BaseAguiEvent {
    type: 'ACTIVITY_SNAPSHOT'
    messageId?: string
    activityType?: string
    content?: {
        tasks?: PlanTask[]
        subagents?: SubagentRow[]
        [key: string]: unknown
    } | null
}

export interface JsonPatchOp {
    op: 'add' | 'replace' | 'remove' | 'copy' | 'move' | 'test'
    path: string
    from?: string
    value?: unknown
}

export interface ActivityDeltaEvent extends BaseAguiEvent {
    type: 'ACTIVITY_DELTA'
    messageId?: string
    activityType?: string
    patch?: JsonPatchOp[]
}

export interface StateSnapshotEvent extends BaseAguiEvent {
    type: 'STATE_SNAPSHOT'
    snapshot?: Record<string, unknown> | null
}

export interface StateDeltaEvent extends BaseAguiEvent {
    type: 'STATE_DELTA'
    delta?: JsonPatchOp[]
}

/** A plain-text fragment of multimodal user content. */
export interface AguiTextPart {
    type: 'text'
    text: string
}

/** Where an uploaded file's bytes come from: inline base64 (`data`) or a `url`. */
export interface AguiInputSource {
    type: 'data' | 'url'
    /** Raw base64 for a `data` source, or the URL for a `url` source. */
    value: string
    mimeType?: string
}

/** An uploaded file as a multimodal user-content part (AG-UI multimodal is input-only). */
export interface AguiFilePart {
    type: 'image' | 'audio' | 'video' | 'document'
    source: AguiInputSource
    metadata?: { name?: string } | null
}

export type AguiContentPart = AguiTextPart | AguiFilePart

/** A message in MESSAGES_SNAPSHOT / RunAgentInput (camelCase wire format). */
export interface AguiMessage {
    id?: string
    role?: 'user' | 'assistant' | 'system' | 'tool' | 'developer' | string
    /** Plain text, or multimodal parts when the user attached files (ADR 0011). */
    content?: string | AguiContentPart[] | null
    name?: string
    toolCalls?: Array<{
        id?: string
        type?: string
        function?: { name?: string; arguments?: string }
    }>
    toolCallId?: string
}

export interface MessagesSnapshotEvent extends BaseAguiEvent {
    type: 'MESSAGES_SNAPSHOT'
    messages?: AguiMessage[]
}

export interface RawEvent extends BaseAguiEvent {
    type: 'RAW'
    event?: unknown
    source?: string
}

export interface CustomEvent extends BaseAguiEvent {
    type: 'CUSTOM'
    name?: string
    value?: unknown
}

// ---------------------------------------------------------------------------
// The union
// ---------------------------------------------------------------------------

export type AguiEvent =
    | RunStartedEvent
    | RunFinishedEvent
    | RunErrorEvent
    | StepStartedEvent
    | StepFinishedEvent
    | TextMessageStartEvent
    | TextMessageContentEvent
    | TextMessageEndEvent
    | TextMessageChunkEvent
    | ReasoningStartEvent
    | ReasoningEndEvent
    | ReasoningMessageStartEvent
    | ReasoningMessageContentEvent
    | ReasoningMessageEndEvent
    | ThinkingStartEvent
    | ThinkingEndEvent
    | ThinkingTextMessageStartEvent
    | ThinkingTextMessageContentEvent
    | ThinkingTextMessageEndEvent
    | ToolCallStartEvent
    | ToolCallArgsEvent
    | ToolCallEndEvent
    | ToolCallResultEvent
    | ActivitySnapshotEvent
    | ActivityDeltaEvent
    | StateSnapshotEvent
    | StateDeltaEvent
    | MessagesSnapshotEvent
    | RawEvent
    | CustomEvent

/** Every event type name the protocol defines (drives the event browser catalog). */
export const AGUI_EVENT_TYPES = [
    'RUN_STARTED',
    'RUN_FINISHED',
    'RUN_ERROR',
    'STEP_STARTED',
    'STEP_FINISHED',
    'TEXT_MESSAGE_START',
    'TEXT_MESSAGE_CONTENT',
    'TEXT_MESSAGE_END',
    'TEXT_MESSAGE_CHUNK',
    'REASONING_START',
    'REASONING_END',
    'REASONING_MESSAGE_START',
    'REASONING_MESSAGE_CONTENT',
    'REASONING_MESSAGE_END',
    'THINKING_START',
    'THINKING_END',
    'THINKING_TEXT_MESSAGE_START',
    'THINKING_TEXT_MESSAGE_CONTENT',
    'THINKING_TEXT_MESSAGE_END',
    'TOOL_CALL_START',
    'TOOL_CALL_ARGS',
    'TOOL_CALL_END',
    'TOOL_CALL_RESULT',
    'ACTIVITY_SNAPSHOT',
    'ACTIVITY_DELTA',
    'STATE_SNAPSHOT',
    'STATE_DELTA',
    'MESSAGES_SNAPSHOT',
    'RAW',
    'CUSTOM',
] as const

export type AguiEventType = (typeof AGUI_EVENT_TYPES)[number]

// ---------------------------------------------------------------------------
// ragbits.* CUSTOM event contracts
//
// A name is reserved here only when the base protocol has no way to carry the
// same information. Concerns AG-UI already covers ride on protocol events:
//   - tool confirmation & escalation → RUN_FINISHED outcome interrupts
//     (reason "tool_call" / "escalation"), answered on the next run
//   - replaceable progress content    → ACTIVITY_SNAPSHOT / ACTIVITY_DELTA
// ---------------------------------------------------------------------------

/** Reserved `ragbits.*` CUSTOM event names the backend may emit. */
export const RAGBITS_CUSTOM = {
    /** Source citation — AG-UI has no citations/sources concept. */
    reference: 'ragbits.reference',
    /** A document used for one answer; its contents are loaded by the host on demand. */
    documentSource: 'ragbits.document_source',
    /** Token usage & cost — AG-UI has no usage reporting. */
    usage: 'ragbits.usage',
    /** Suggested next user messages — no AG-UI equivalent. */
    followupMessages: 'ragbits.followup_messages',
    /** Server-generated conversation title — no AG-UI equivalent. */
    conversationSummary: 'ragbits.conversation_summary',
    /** Outbound image — AG-UI multimodal covers input only. */
    image: 'ragbits.image',
    /** Outbound produced file of any type — AG-UI multimodal covers input only. */
    artifact: 'ragbits.artifact',
    /** Write-time classification labels for the turn — no AG-UI equivalent. */
    annotations: 'ragbits.annotations',
    /** How full the model's context is against the compaction budget — no AG-UI equivalent. */
    contextUsage: 'ragbits.context_usage',
    /** A compaction of the conversation's history, started and done — no AG-UI equivalent. */
    compaction: 'ragbits.compaction',
    /** How to show a tool call: a readable label, what it was asked, whether it failed — AG-UI
     *  names a call by its function and carries its result as a bare string. */
    toolDisplay: 'ragbits.tool_display',
    /** One event of a sub-agent's run, nested in the turn's stream — AG-UI has no nested runs, and
     *  an unwrapped inner `RUN_STARTED` / `RUN_FINISHED` would read as the turn's own lifecycle. */
    subagent: 'ragbits.subagent',
} as const

export type RagbitsCustomName =
    (typeof RAGBITS_CUSTOM)[keyof typeof RAGBITS_CUSTOM]

export const RAGBITS_CUSTOM_NAMES = Object.values(
    RAGBITS_CUSTOM
) as RagbitsCustomName[]

/**
 * Log-only record of the interrupts a resume run answered, stored first in its turn and never
 * streamed (ADR 0150). The run's `resume` input itself is not stored, so replay folds this to keep
 * answered confirmation cards decided.
 */
export const RESUME_DECISIONS_EVENT = 'ragbits.resume_decisions'

export interface ResumeDecisionsPayload {
    /**
     * `answered` marks a resolved interrupt whose payload answered its question rather than approved a
     * tool — a choice from its `response_schema` (ADR 0205). Its `approved` is `false` only because
     * it approves nothing; the fold reads it as answered, never as declined. `edited` marks an
     * approval that changed the call's arguments (`editedArgs`, ADR 0217); the arguments are not kept.
     */
    decisions?: { interrupt_id: string; approved: boolean; answered?: boolean; edited?: boolean }[]
}

/**
 * The turn is admitted but waits for the conversation's previous turn to finish committing. Sent
 * before `RUN_STARTED`, so the wait it explains is longer than the model alone would make it.
 */
export const TURN_WAITING_EVENT = 'ragbits.turn_waiting'

export interface TurnWaitingPayload {
    /** Why the turn waits; `previous_turn_saving` is the one reason the server sends today. */
    reason?: string
}

/**
 * The conversation's previous turn was dropped at commit after its reader had gone (a persistence
 * refusal, an erasure, a revoked grant). Sent right after the next turn's `RUN_STARTED`; the turn
 * it arrives in runs normally.
 */
export const TURN_NOT_SAVED_EVENT = 'ragbits.turn_not_saved'

export interface TurnNotSavedPayload {
    message?: string
}

export interface ReferencePayload {
    title?: string
    content?: string
    url?: string | null
}

/** `ragbits.tool_display`: merged into the tool call of `toolCallId`; sent once that call has started. */
export interface ToolDisplayPayload {
    toolCallId?: string
    /** Shown in place of the function name. */
    label?: string
    /** What the call was asked, in words ("Searching Drive: Open Forum"). */
    detail?: string
    /** The call returned an error rather than a result. */
    failed?: boolean
    /** The call this one runs under (a sub-agent's call under its delegation); shown nested in it.
     *  Send it right after the call's `TOOL_CALL_START`: until it arrives the call shows on its own. */
    parentToolCallId?: string
}

/**
 * `ragbits.subagent` — one event of a sub-agent run, wrapped so it never reads as the turn's own.
 * Every envelope of one `runId` carries one inner event, serialized exactly as on the wire: first
 * `RUN_STARTED`, then text, tool calls, reasoning and customs (a nested `ragbits.subagent` when the
 * sub-agent calls one of its own), then one `RUN_FINISHED` (its `result` is the structured output)
 * or `RUN_ERROR`. A run the turn ended before its terminal is ended by the turn's own.
 */
export interface SubagentPayload {
    /** The sub-run's id, unique within the conversation. */
    runId?: string
    /** The registered sub-agent name, e.g. `researcher`. */
    name?: string
    /** One AG-UI event of the sub-run. */
    event?: AguiEvent
    /** Only with `RUN_STARTED`: a human title. */
    label?: string | null
    /** Only with `RUN_STARTED`: the SDK it runs on (`pydantic_ai`, `openai_agents`, …). */
    framework?: string | null
    /** Only with `RUN_STARTED`: the orchestrator's tool call that delegated to it. */
    parentToolCallId?: string | null
    /** Only with `RUN_STARTED`: the validated input it was given. */
    input?: unknown
}

export interface ModelUsage {
    n_requests?: number
    estimated_cost?: number
    prompt_tokens?: number
    completion_tokens?: number
    total_tokens?: number
}

export interface UsagePayload {
    usage?: Record<string, ModelUsage>
}

export interface FollowupMessagesPayload {
    messages?: string[]
}

export interface ConversationSummaryPayload {
    summary?: string
}

export interface ImagePayload {
    id?: string
    url?: string
}

/** `ragbits.artifact` — a file the agent produced. `url` points at `GET /blobs/{id}`. */
export interface ArtifactPayload {
    id?: string
    name?: string
    mimeType?: string
    url?: string
}

/** `ragbits.document_source` — an application-owned document cited by an assistant message. */
export interface DocumentSourcePayload {
    id: string
    messageId: string
    title: string
    /** Application-defined locator details (for example, a revision or page number). */
    metadata?: Record<string, unknown>
}

/** `ragbits.annotations` — the turn's write-time labels, keyed by dimension (topic, language, …). */
export interface AnnotationsPayload {
    annotations?: Record<string, string[]>
}

/**
 * `ragbits.context_usage` — the conversation against its token budget (ADR 0157), sent before
 * every model request and after every run, so the last one in the log is the current reading.
 * `budget_tokens` is the gauge's 100% and the point where compaction starts; `resolved` is false
 * when the model's window was a guess.
 */
export interface ContextUsagePayload {
    used_tokens?: number
    budget_tokens?: number
    window_tokens?: number
    resolved?: boolean
}

/** Why a compaction ran: the budget was reached, or the writer asked (`/compact`). */
export type CompactionReason = 'auto' | 'manual'

/**
 * `ragbits.compaction` — `phase: "started"` while the history is compacted, then `phase: "done"`
 * with the token counts either side and the summary that replaced the earlier turns (null when a
 * cheaper tier was enough). `prepared` says it started from the summary made in the background.
 */
export interface CompactionPayload {
    phase?: 'started' | 'done'
    reason?: CompactionReason
    before_tokens?: number
    after_tokens?: number
    summary?: string | null
    prepared?: boolean
}

// ---------------------------------------------------------------------------
// Interrupt metadata contracts (RUN_FINISHED outcome interrupts)
// ---------------------------------------------------------------------------

/** `metadata` of an interrupt asking to confirm a tool call. */
export interface ConfirmationInterruptMetadata {
    tool_name?: string
    tool_description?: string
    arguments?: Record<string, unknown>
    /** What a host's own card shows beyond the call (a preview of the change); the default card ignores it. */
    details?: Record<string, unknown>
}

/** The interrupt `reason` of a set of questions the agent asks the user (the `ask_user` tool). */
export const QUESTIONNAIRE_REASON = 'questionnaire'

/** One question of a questionnaire: answered by picking `options` and/or in the user's own words. */
export interface QuestionnaireQuestion {
    id: string
    question: string
    /** The answers to pick from; empty for a question answered only in words. */
    options: string[]
    /** Several options may be picked (only with `options`). */
    multiple: boolean
    hint?: string
}

export interface Questionnaire {
    title: string | null
    questions: QuestionnaireQuestion[]
}

/**
 * The answers to a questionnaire — the resume payload, and what a replayed card shows. `<id>` holds
 * the picked option (an array of them when the question is `multiple`), `<id>_other` the user's own
 * words; a question left blank has neither key.
 */
export type QuestionnaireAnswer = Record<string, unknown>

/** `metadata` of an interrupt with reason `"questionnaire"`. */
export interface QuestionnaireInterruptMetadata {
    questionnaire?: { title?: string; questions?: Partial<QuestionnaireQuestion>[] }
}

/** `metadata` of an interrupt with reason "escalation". */
export interface EscalationPayload {
    reason?: string
    target?: { queue?: string; skill?: string }
    priority?: string
    summary?: string
    context_ref?: string
}
