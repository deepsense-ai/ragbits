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
    decisions?: { interrupt_id: string; approved: boolean }[]
}

export interface ReferencePayload {
    title?: string
    content?: string
    url?: string | null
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

/** `ragbits.annotations` — the turn's write-time labels, keyed by dimension (topic, language, …). */
export interface AnnotationsPayload {
    annotations?: Record<string, string[]>
}

// ---------------------------------------------------------------------------
// Interrupt metadata contracts (RUN_FINISHED outcome interrupts)
// ---------------------------------------------------------------------------

/** `metadata` of an interrupt asking to confirm a tool call. */
export interface ConfirmationInterruptMetadata {
    tool_name?: string
    tool_description?: string
    arguments?: Record<string, unknown>
}

/** `metadata` of an interrupt with reason "escalation". */
export interface EscalationPayload {
    reason?: string
    target?: { queue?: string; skill?: string }
    priority?: string
    summary?: string
    context_ref?: string
}
