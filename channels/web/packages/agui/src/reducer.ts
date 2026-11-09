/**
 * The pure fold: `Conversation = foldLog(entries)`.
 *
 * A conversation is a pure function of its log. The log is AG-UI events as
 * received from the wire, plus three local entry types the client itself
 * appends (`USER_MESSAGE`, `CONFIRMATION_RESPONSE`, `RUN_CANCELLED`) so that
 * user actions are part of the same replayable record.
 *
 * Every update is an immutable path-copy: only the changed timeline item and
 * the containers above it get new identities, so memoized item components
 * skip re-rendering untouched blocks.
 */
import type {
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    AguiContentPart,
    AguiEvent,
    AguiMessage,
    AnnotationsPayload,
    ArtifactPayload,
    CompactionPayload,
    CompactionReason,
    ContextUsagePayload,
    CustomEvent,
    DocumentSourcePayload,
    EscalationPayload,
    FollowupMessagesPayload,
    ImagePayload,
    MessagesSnapshotEvent,
    ModelUsage,
    PlanTask,
    Questionnaire,
    QuestionnaireAnswer,
    ReferencePayload,
    ToolDisplayPayload,
    ResumeDecisionsPayload,
    TurnNotSavedPayload,
    TurnWaitingPayload,
    RunFinishedEvent,
    RunInterrupt,
    SubagentPayload,
    SubagentRow,
    UsagePayload,
} from './events'
import {
    QUESTIONNAIRE_REASON,
    RESUME_DECISIONS_EVENT,
    RAGBITS_CUSTOM,
    TURN_NOT_SAVED_EVENT,
    TURN_WAITING_EVENT,
} from './events'
import { applyJsonPatch } from './jsonPatch'

// ---------------------------------------------------------------------------
// Local log entries (client-originated; never sent on the wire)
// ---------------------------------------------------------------------------

/**
 * A file the user attached to a message. Carries inline base64 `data` when just sent (so the run
 * input can embed the bytes for the model); carries a `/blobs/{id}` `url` when restored from server
 * history (the bytes are dehydrated to the blob store — *Blob* in `core/CONTEXT.md`). Only `name`/`mimeType`
 * are needed to render the chip.
 */
export interface UserAttachment {
    name: string
    mimeType: string
    /** Multimodal part type: `image` for images, else `document`. */
    kind: 'image' | 'audio' | 'video' | 'document'
    data?: string
    url?: string
}

export interface UserMessageEntry {
    type: 'USER_MESSAGE'
    id: string
    content: string
    attachments?: UserAttachment[]
    /** Who wrote this turn, when it wasn't the conversation's owner — a conversation shared with
     *  write access has more than one possible author (ADR 0017). Absent means the owner, which
     *  is also how every turn recorded before write sharing reads. */
    authorName?: string
    /** `false` when `id` was made up on the client because the replay carried none, so the server
     *  has no message under it. Absent means the id is the one the server stores. */
    stored?: boolean
}

export interface ConfirmationResponseEntry {
    type: 'CONFIRMATION_RESPONSE'
    confirmationId: string
    confirmed: boolean
    /** The answer waits for the run's other cards before it is sent (ADR 0217). */
    queued?: boolean
    /** The approval changed the call's arguments (ADR 0217). */
    edited?: boolean
    /** A questionnaire's answers: the card is `answered`, neither approved nor declined. */
    answer?: QuestionnaireAnswer
}

/** Appended when the user aborts a streaming run. */
export interface RunCancelledEntry {
    type: 'RUN_CANCELLED'
}

export type LocalEntry =
    | UserMessageEntry
    | ConfirmationResponseEntry
    | RunCancelledEntry

export type LogEntry = AguiEvent | LocalEntry

// ---------------------------------------------------------------------------
// Timeline items — the view model the fold produces
// ---------------------------------------------------------------------------

export interface UserItem {
    kind: 'user'
    key: string
    id: string
    text: string
    attachments?: UserAttachment[]
    /** Who wrote this turn, when it wasn't the conversation's owner (ADR 0017). Absent means
     *  the owner — which is also how every turn recorded before write sharing reads. */
    authorName?: string
    /** `false` when `id` was made up on the client (a replay or a snapshot that carried none), so
     *  the server has no message stored under it. Absent means the id is the stored one. */
    stored?: boolean
}

export interface TextItem {
    kind: 'text'
    key: string
    messageId: string
    text: string
    streaming: boolean
}

export interface ReasoningItem {
    kind: 'reasoning'
    key: string
    messageId: string
    text: string
    streaming: boolean
}

export type ToolPhase = 'streaming-args' | 'executing' | 'complete'

export interface ToolItem {
    kind: 'tool'
    key: string
    toolCallId: string
    name: string
    args: string
    result: string | null
    phase: ToolPhase
    /** From `ragbits.tool_display`: shown in place of `name`. */
    label?: string
    /** From `ragbits.tool_display`: what the call was asked, in words. */
    detail?: string
    /** From `ragbits.tool_display`: the call returned an error. */
    failed?: boolean
    /** From `ragbits.tool_display`: the call this one runs under; the grouped timeline shows it nested in it. */
    parentToolCallId?: string
}

export interface PlanItem {
    kind: 'plan'
    key: string
    activityId: string
    tasks: PlanTask[]
    /** Fold-internal: raw tool-call args accumulated by planToolPlugin. */
    source?: string
}

/**
 * A multi-agent fan-out's live progress card, folded from ACTIVITY_SNAPSHOT/DELTA with
 * activityType "SUBAGENTS" (parallel to the PLAN special-case). Rows flip status and gain
 * findings in place as each subagent runs.
 */
export interface SubagentsItem {
    kind: 'subagents'
    key: string
    activityId: string
    rows: SubagentRow[]
}

export type SubagentStatus = 'running' | 'completed' | 'failed' | 'cancelled'

/**
 * One sub-agent run the turn delegated to, folded from its `ragbits.subagent` envelopes. Its inner
 * events fold with this same reducer into `conversation`, so what it did renders like any
 * conversation — and a sub-agent it called is a `subagent` item in there, recursively.
 *
 * `running` from the first envelope until the inner `RUN_FINISHED` (`completed`, `output` its
 * `result`) or `RUN_ERROR` (`failed`). A run the turn ended first — finished, failed or stopped
 * while the sub-agent was still at work — is `cancelled`; a terminal that still arrives (a replayed
 * log) settles it.
 */
export interface SubagentItem {
    kind: 'subagent'
    /** `subagent:${runId}` */
    key: string
    runId: string
    /** The registered sub-agent name. */
    name: string
    /** Human title; show `label ?? name`. */
    label: string | null
    /** The SDK it runs on (`pydantic_ai`, `openai_agents`, …). */
    framework: string | null
    /** The orchestrator's tool call that delegated to it, when known. */
    parentToolCallId: string | null
    /** The validated input it was given; null until its `RUN_STARTED` says. */
    input: unknown
    status: SubagentStatus
    /** The structured output (`RUN_FINISHED.result`); undefined until it finished. */
    output: unknown
    /** `RUN_ERROR.message` when it failed. */
    error: string | null
    /** The inner run, folded. */
    conversation: Conversation
}

export interface ActivityItem {
    kind: 'activity'
    key: string
    activityId: string
    activityType: string
    content: unknown
}

export interface ImageItem {
    kind: 'image'
    key: string
    id: string
    url: string
}

export interface ArtifactItem {
    kind: 'artifact'
    key: string
    id: string
    name: string
    mimeType: string
    url: string
}

export interface ReferenceItem {
    kind: 'reference'
    key: string
    title: string
    content: string
    url: string | null
}

export interface DocumentSourceItem extends DocumentSourcePayload {
    kind: 'document_source'
    key: string
}

/** Write-time classification labels for the turn, folded from a `ragbits.annotations` event. */
export interface AnnotationsItem {
    kind: 'annotations'
    key: string
    annotations: Record<string, string[]>
}

/** `answered`: the interrupt asked a question and got an answer — not an approval, not a decline. */
/**
 * `skipped`: the user sent a message past the card without answering it. A resume answers only the
 * latest run's interrupts (ADR 0005), so nothing can answer it any more, and the call did not run
 * (ADR 0217).
 */
export type ConfirmationDecision = 'pending' | 'confirmed' | 'declined' | 'answered' | 'skipped'

export interface ConfirmationItem {
    kind: 'confirmation'
    key: string
    confirmationId: string
    /** The tool call the card holds, when the interrupt names it (its `toolCallId`). */
    toolCallId?: string
    toolName: string
    description: string
    args: Record<string, unknown>
    /** `metadata.details` as the server sent it, for a host's own card; the default card ignores it. */
    details?: Record<string, unknown>
    decision: ConfirmationDecision
    /**
     * Answered here, but not sent yet: the run raised other cards still pending, and the answers go
     * out together in one resume once none is (ADR 0217). Cleared when the last of them is answered
     * and the answers go out.
     */
    queued?: boolean
    /** Approved with the user's edits to the arguments (ADR 0217); `args` still holds the proposed ones. */
    edited?: boolean
    /** Set when the interrupt asks questions (reason `"questionnaire"`) rather than to run a tool. */
    questionnaire?: Questionnaire
    /** The questionnaire's answers, once given. */
    answer?: QuestionnaireAnswer
}

export interface EscalationItem {
    kind: 'escalation'
    key: string
    reason: string
    queue: string | null
    skill: string | null
    priority: string | null
    summary: string | null
}

export interface ErrorItem {
    kind: 'error'
    key: string
    message: string
    code: string | null
}

export type CompactionPhase = 'running' | 'done' | 'interrupted'

/**
 * A compaction of the conversation's history (ADR 0157), at the place in the timeline it ran.
 *
 * One item for the pair of `ragbits.compaction` events: `running` from `phase: "started"`, `done`
 * once `phase: "done"` lands on the same item. A run that ends before the compaction reports back
 * leaves it `interrupted`; a `done` that still arrives (a replayed log) settles it.
 */
export interface CompactionItem {
    kind: 'compaction'
    key: string
    phase: CompactionPhase
    reason: CompactionReason
    beforeTokens: number | null
    afterTokens: number | null
    /** The summary that replaced the earlier turns; null when a cheaper tier was enough. */
    summary: string | null
    /** It started from the summary prepared in the background (a `/compact` still folds in the rest). */
    prepared: boolean
}

export interface StepItem {
    kind: 'step'
    key: string
    stepName: string
    status: 'started' | 'finished'
}

/**
 * An application-defined item produced by an EventPlugin (or synthesized by
 * the renderer registry from an unknown CUSTOM event). `name` is the CUSTOM
 * event name; `data` is whatever the plugin folded out of the payload.
 */
export interface CustomItem {
    kind: 'custom'
    key: string
    name: string
    data: unknown
}

/** Fallback: any event the fold has no richer shape for stays visible as-is. */
export interface EventItem {
    kind: 'event'
    key: string
    event: AguiEvent
}

export type TimelineItem =
    | UserItem
    | TextItem
    | ReasoningItem
    | ToolItem
    | PlanItem
    | SubagentsItem
    | SubagentItem
    | ActivityItem
    | ImageItem
    | ArtifactItem
    | ReferenceItem
    | DocumentSourceItem
    | AnnotationsItem
    | ConfirmationItem
    | EscalationItem
    | ErrorItem
    | CompactionItem
    | StepItem
    | CustomItem
    | EventItem

// ---------------------------------------------------------------------------
// Conversation
// ---------------------------------------------------------------------------

/**
 * `RUN_ERROR` codes the turn notice renders itself, so the fold appends no timeline block for them.
 *
 * Both mean "nothing was recorded": the turn was refused before it started, or it ran and its
 * persist was dropped (ADR 0056). Every other code keeps the generic error block — `not_found`,
 * `unknown_agent`, the attachment refusals and the provider failures are all things a writer reads
 * once, in place, with no action attached.
 */
/** Input refusals emitted before RUN_STARTED; the writer can edit and resend the draft. */
export const INPUT_REFUSAL_CODES: ReadonlySet<string> = new Set([
    'request_rejected', 'too_many_attachments', 'attachment_too_large',
    'attachment_type_not_allowed', 'attachment_invalid', 'attachments_too_large',
])

export const NOTICE_OWNED_ERROR_CODES: ReadonlySet<string> = new Set([
    ...INPUT_REFUSAL_CODES,
    'conversation_busy',
    'turn_not_saved',
])

/**
 * The context gauge's reading, from the last `ragbits.context_usage` in the log (ADR 0157).
 * `budgetTokens` is 100% and the auto-compact point; `resolved` is false when the window is a guess.
 */
export interface ContextUsage {
    usedTokens: number
    budgetTokens: number
    windowTokens: number
    resolved: boolean
}

export type ConversationStatus =
    | 'idle'
    | 'running'
    | 'awaiting-confirmation'
    | 'error'

export interface Conversation {
    threadId: string | null
    runId: string | null
    status: ConversationStatus
    items: TimelineItem[]
    /** Index from item key to position in `items` (fold-internal, but harmless to read). */
    byKey: Record<string, number>
    /** Latest AG-UI shared state (STATE_SNAPSHOT / STATE_DELTA). */
    state: Record<string, unknown> | null
    /** Latest `ragbits.usage` payload, keyed by model name. */
    usage: Record<string, ModelUsage> | null
    /** Latest `ragbits.context_usage` reading; null until the server sends one. */
    contextUsage: ContextUsage | null
    /** Latest `ragbits.followup_messages` suggestions (cleared when a run starts). */
    followups: string[]
    /** Conversation title from `ragbits.conversation_summary`. */
    title: string | null
    /**
     * Why the turn in flight has not started yet (`ragbits.turn_waiting`), e.g.
     * `previous_turn_saving`; null once it has (`RUN_STARTED`) or ended.
     */
    waitingReason: string | null
    /**
     * The server's word that the previous turn was not saved (`ragbits.turn_not_saved`): a notice,
     * not an error — the turn it arrived in runs on. Cleared by the next send.
     */
    turnNotSaved: string | null
    error: string | null
    /**
     * The `RUN_ERROR` code behind `error`, when the server sent one.
     *
     * Kept beside the message because the turn notice has to tell a refusal
     * (`conversation_busy`) and a dropped turn (`turn_not_saved`) apart from an
     * ordinary transport failure, and the wording alone cannot carry that — the
     * divergence heuristic fires on any transition into `'error'`, which is
     * exactly what those two produce (ADR 0056).
     */
    errorCode: string | null
}

export function emptyConversation(): Conversation {
    return {
        threadId: null,
        runId: null,
        status: 'idle',
        items: [],
        byKey: {},
        state: null,
        usage: null,
        contextUsage: null,
        followups: [],
        title: null,
        waitingReason: null,
        turnNotSaved: null,
        error: null,
        errorCode: null,
    }
}

// ---------------------------------------------------------------------------
// Extensibility — plugins fold events the core doesn't know about
// ---------------------------------------------------------------------------

/**
 * A plugin folds an event the core reducer has no (or the wrong) shape for.
 * Match either a CUSTOM event `name` (the recommended AG-UI extension point:
 * `CUSTOM { name: "myapp.chart", value: {...} }`) or any event via `matches`.
 * Plugins run before the built-in fold, so they can also override built-ins.
 *
 * `reduce` must stay pure. Use the exported helpers (`appendTimelineItem`,
 * `upsertTimelineItem`, `sequenceKey`) to keep updates immutable, e.g.:
 *
 *   const chartPlugin: EventPlugin = {
 *       name: 'myapp.chart',
 *       reduce: (conv, event) =>
 *           appendTimelineItem(conv, {
 *               kind: 'custom',
 *               key: sequenceKey(conv, 'chart'),
 *               name: 'myapp.chart',
 *               data: (event as CustomEvent).value,
 *           }),
 *   }
 */
export interface EventPlugin {
    /** CUSTOM event name this plugin folds (e.g. "myapp.chart"). */
    name?: string
    /** Alternatively, match arbitrary wire events (new/unknown types). */
    matches?: (event: AguiEvent) => boolean
    /** Fold the matched event into the conversation. */
    reduce: (conv: Conversation, event: AguiEvent) => Conversation
}

const LOCAL_ENTRY_TYPES = new Set([
    'USER_MESSAGE',
    'CONFIRMATION_RESPONSE',
    'RUN_CANCELLED',
])

function pluginFor(
    plugins: readonly EventPlugin[] | undefined,
    entry: LogEntry
): EventPlugin | undefined {
    if (!plugins || plugins.length === 0) return undefined
    if (LOCAL_ENTRY_TYPES.has(entry.type)) return undefined
    const event = entry as AguiEvent
    return plugins.find(
        (plugin) =>
            (plugin.name !== undefined &&
                event.type === 'CUSTOM' &&
                (event as CustomEvent).name === plugin.name) ||
            (plugin.matches !== undefined && plugin.matches(event))
    )
}

// ---------------------------------------------------------------------------
// Immutable helpers
// ---------------------------------------------------------------------------

function appendItem(conv: Conversation, item: TimelineItem): Conversation {
    return {
        ...conv,
        items: [...conv.items, item],
        byKey: { ...conv.byKey, [item.key]: conv.items.length },
    }
}

function replaceItem(
    conv: Conversation,
    index: number,
    item: TimelineItem
): Conversation {
    const items = [...conv.items]
    items[index] = item
    return { ...conv, items }
}

/** Update the item at `key` if present; otherwise append `create()`. */
function upsertItem<T extends TimelineItem>(
    conv: Conversation,
    key: string,
    create: () => T,
    update: (item: T) => T
): Conversation {
    const index = conv.byKey[key]
    if (index === undefined) return appendItem(conv, update(create()))
    return replaceItem(conv, index, update(conv.items[index] as T))
}

/** Update the item at `key` if present; no-op otherwise. */
function patchItem<T extends TimelineItem>(
    conv: Conversation,
    key: string,
    update: (item: T) => T
): Conversation {
    const index = conv.byKey[key]
    if (index === undefined) return conv
    return replaceItem(conv, index, update(conv.items[index] as T))
}

/** Key for otherwise-unkeyed appended items; unique within one conversation. */
function seqKey(conv: Conversation, prefix: string): string {
    return `${prefix}:${conv.items.length}`
}

// Public aliases for plugin authors — the same immutable primitives the core
// fold is built from.
export const appendTimelineItem = appendItem
export const upsertTimelineItem = upsertItem
export const patchTimelineItem = patchItem
export const sequenceKey = seqKey

function fallback(conv: Conversation, event: AguiEvent): Conversation {
    return appendItem(conv, {
        kind: 'event',
        key: seqKey(conv, 'event'),
        event,
    })
}

/** Close all still-streaming items (end of run, error, cancel). A sub-agent still at work is
 *  cancelled with everything inside it: nothing streams into a run that has ended. */
function finalizeStreaming(conv: Conversation): Conversation {
    let changed = false
    const items = conv.items.map((item): TimelineItem => {
        if (
            (item.kind === 'text' || item.kind === 'reasoning') &&
            item.streaming
        ) {
            changed = true
            return { ...item, streaming: false }
        }
        if (item.kind === 'tool' && item.phase !== 'complete') {
            changed = true
            return { ...item, phase: 'complete' }
        }
        if (item.kind === 'compaction' && item.phase === 'running') {
            changed = true
            return { ...item, phase: 'interrupted' }
        }
        if (item.kind === 'subagent' && item.status === 'running') {
            changed = true
            return {
                ...item,
                status: 'cancelled',
                conversation: reduceEntry(item.conversation, { type: 'RUN_CANCELLED' }),
            }
        }
        return item
    })
    return changed ? { ...conv, items } : conv
}

function hasPendingConfirmation(conv: Conversation): boolean {
    return conv.items.some(
        (item) => item.kind === 'confirmation' && item.decision === 'pending'
    )
}

// ---------------------------------------------------------------------------
// Keys
// ---------------------------------------------------------------------------

const textKey = (messageId: string) => `text:${messageId}`
const toolKey = (toolCallId: string) => `tool:${toolCallId}`
const planKey = (activityId: string) => `plan:${activityId}`
const subagentsKey = (activityId: string) => `subagents:${activityId}`
const confirmationKey = (id: string) => `confirm:${id}`
const subagentKey = (runId: string) => `subagent:${runId}`

/** THINKING_* events carry no messageId; fall back to a per-run reasoning key. */
function reasoningKey(conv: Conversation, messageId?: string): string {
    return `reasoning:${messageId ?? `run-${conv.runId ?? 'unstarted'}`}`
}

// ---------------------------------------------------------------------------
// The fold
// ---------------------------------------------------------------------------

export function foldLog(
    entries: readonly LogEntry[],
    base?: Conversation,
    plugins?: readonly EventPlugin[]
): Conversation {
    return entries.reduce(
        (conv, entry) => reduceEntry(conv, entry, plugins),
        base ?? emptyConversation()
    )
}

export function reduceEntry(
    conv: Conversation,
    entry: LogEntry,
    plugins?: readonly EventPlugin[]
): Conversation {
    const plugin = pluginFor(plugins, entry)
    if (plugin) return plugin.reduce(conv, entry as AguiEvent)

    switch (entry.type) {
        // ----- local entries -------------------------------------------------
        case 'USER_MESSAGE':
            // A send retires the previous turn's error whole — code included — or the
            // notice would keep claiming the in-flight message "wasn't sent" until
            // RUN_STARTED clears it (ADR 0056).
            return appendItem(
                {
                    ...withPendingSkipped(conv),
                    followups: [],
                    waitingReason: null,
                    turnNotSaved: null,
                    error: null,
                    errorCode: null,
                },
                {
                    kind: 'user',
                    key: `user:${entry.id}`,
                    id: entry.id,
                    text: entry.content,
                    ...(entry.attachments?.length
                        ? { attachments: entry.attachments }
                        : {}),
                    ...(entry.authorName
                        ? { authorName: entry.authorName }
                        : {}),
                    ...(entry.stored === false ? { stored: false } : {}),
                }
            )

        case 'CONFIRMATION_RESPONSE':
            return decideConfirmation(
                // The answer that is not held sends the held ones with it (ADR 0217).
                entry.queued ? conv : withQueuedAnswersSent(conv),
                entry.confirmationId,
                isRecord(entry.answer) ? 'answered' : entry.confirmed ? 'confirmed' : 'declined',
                {
                    queued: entry.queued === true,
                    edited: entry.edited === true,
                    ...(isRecord(entry.answer) && { answer: entry.answer }),
                }
            )

        case 'RUN_CANCELLED':
            return { ...finalizeStreaming(conv), status: 'idle', waitingReason: null }

        // ----- lifecycle ------------------------------------------------------
        case 'RUN_STARTED':
            return {
                ...conv,
                threadId: entry.threadId ?? conv.threadId,
                runId: entry.runId ?? conv.runId,
                status: 'running',
                followups: [],
                waitingReason: null,
                error: null,
                errorCode: null,
            }

        case 'RUN_FINISHED': {
            let next = finalizeStreaming(conv)
            for (const interrupt of interruptsOf(entry)) {
                next = applyInterrupt(next, interrupt)
            }
            return {
                ...next,
                waitingReason: null,
                status: hasPendingConfirmation(next)
                    ? 'awaiting-confirmation'
                    : 'idle',
            }
        }

        case 'RUN_ERROR': {
            const message = entry.message ?? 'Agent run failed'
            const code = entry.code ?? null
            const next = finalizeStreaming(conv)
            return {
                // The turn notice speaks for these two codes, so the timeline stays quiet: one
                // event gets one rendering, rather than a red block and a banner saying different
                // words about the same refusal (ADR 0056). The error is still recorded — only the
                // block is withheld.
                ...(NOTICE_OWNED_ERROR_CODES.has(code as string)
                    ? next
                    : appendItem(next, {
                          kind: 'error',
                          key: seqKey(conv, 'error'),
                          message,
                          code,
                      })),
                status: 'error',
                waitingReason: null,
                error: message,
                errorCode: code,
            }
        }

        case 'STEP_STARTED':
        case 'STEP_FINISHED': {
            const stepName = entry.stepName ?? 'step'
            const status = entry.type === 'STEP_STARTED' ? 'started' : 'finished'
            return upsertItem<StepItem>(
                conv,
                `step:${stepName}`,
                () => ({
                    kind: 'step',
                    key: `step:${stepName}`,
                    stepName,
                    status,
                }),
                (item) => ({ ...item, status })
            )
        }

        // ----- text -----------------------------------------------------------
        case 'TEXT_MESSAGE_START': {
            const messageId = entry.messageId ?? seqKey(conv, 'msg')
            return appendItem(conv, {
                kind: 'text',
                key: textKey(messageId),
                messageId,
                text: '',
                streaming: true,
            })
        }

        case 'TEXT_MESSAGE_CONTENT':
        case 'TEXT_MESSAGE_CHUNK': {
            const delta = entry.delta ?? ''
            const messageId = entry.messageId ?? lastTextMessageId(conv)
            if (messageId === null) {
                return delta === '' ? conv : fallback(conv, entry)
            }
            return upsertItem<TextItem>(
                conv,
                textKey(messageId),
                () => ({
                    kind: 'text',
                    key: textKey(messageId),
                    messageId,
                    text: '',
                    streaming: true,
                }),
                (item) => ({ ...item, text: item.text + delta })
            )
        }

        case 'TEXT_MESSAGE_END': {
            const messageId = entry.messageId ?? lastTextMessageId(conv)
            if (messageId === null) return conv
            return patchItem<TextItem>(conv, textKey(messageId), (item) => ({
                ...item,
                streaming: false,
            }))
        }

        // ----- reasoning --------------------------------------------------------
        case 'REASONING_START':
        case 'REASONING_MESSAGE_START':
        case 'THINKING_START':
        case 'THINKING_TEXT_MESSAGE_START': {
            const messageId =
                'messageId' in entry ? entry.messageId : undefined
            const key = reasoningKey(conv, messageId)
            return upsertItem<ReasoningItem>(
                conv,
                key,
                () => ({
                    kind: 'reasoning',
                    key,
                    messageId: messageId ?? key,
                    text: '',
                    streaming: true,
                }),
                (item) => ({ ...item, streaming: true })
            )
        }

        case 'REASONING_MESSAGE_CONTENT':
        case 'THINKING_TEXT_MESSAGE_CONTENT': {
            const messageId =
                'messageId' in entry ? entry.messageId : undefined
            const key = reasoningKey(conv, messageId)
            const delta = entry.delta ?? ''
            return upsertItem<ReasoningItem>(
                conv,
                key,
                () => ({
                    kind: 'reasoning',
                    key,
                    messageId: messageId ?? key,
                    text: '',
                    streaming: true,
                }),
                (item) => ({ ...item, text: item.text + delta })
            )
        }

        case 'REASONING_MESSAGE_END':
        case 'REASONING_END':
        case 'THINKING_END':
        case 'THINKING_TEXT_MESSAGE_END': {
            const messageId =
                'messageId' in entry ? entry.messageId : undefined
            return patchItem<ReasoningItem>(
                conv,
                reasoningKey(conv, messageId),
                (item) => ({ ...item, streaming: false })
            )
        }

        // ----- tool calls -------------------------------------------------------
        case 'TOOL_CALL_START': {
            const toolCallId = entry.toolCallId ?? seqKey(conv, 'tc')
            return appendItem(conv, {
                kind: 'tool',
                key: toolKey(toolCallId),
                toolCallId,
                name: entry.toolCallName ?? 'tool',
                args: '',
                result: null,
                phase: 'streaming-args',
            })
        }

        case 'TOOL_CALL_ARGS': {
            if (!entry.toolCallId) return fallback(conv, entry)
            const delta = entry.delta ?? ''
            return upsertItem<ToolItem>(
                conv,
                toolKey(entry.toolCallId),
                () => ({
                    kind: 'tool',
                    key: toolKey(entry.toolCallId!),
                    toolCallId: entry.toolCallId!,
                    name: 'tool',
                    args: '',
                    result: null,
                    phase: 'streaming-args',
                }),
                (item) => ({ ...item, args: item.args + delta })
            )
        }

        case 'TOOL_CALL_END': {
            if (!entry.toolCallId) return conv
            return patchItem<ToolItem>(
                conv,
                toolKey(entry.toolCallId),
                (item) => ({ ...item, phase: 'executing' })
            )
        }

        case 'TOOL_CALL_RESULT': {
            if (!entry.toolCallId) return fallback(conv, entry)
            const withResult = upsertItem<ToolItem>(
                conv,
                toolKey(entry.toolCallId),
                () => ({
                    kind: 'tool',
                    key: toolKey(entry.toolCallId!),
                    toolCallId: entry.toolCallId!,
                    name: 'tool',
                    args: '',
                    result: null,
                    phase: 'complete',
                }),
                (item) => ({
                    ...item,
                    result: entry.content ?? null,
                    phase: 'complete',
                })
            )
            return withQuestionnaireAnswer(withResult, entry.toolCallId, entry.content)
        }

        // ----- activity & state --------------------------------------------------
        case 'ACTIVITY_SNAPSHOT':
            return applyActivitySnapshot(conv, entry)

        case 'ACTIVITY_DELTA':
            return applyActivityDelta(conv, entry)

        case 'STATE_SNAPSHOT':
            return { ...conv, state: entry.snapshot ?? {} }

        case 'STATE_DELTA': {
            try {
                const state = applyJsonPatch(
                    conv.state ?? {},
                    entry.delta ?? []
                ) as Record<string, unknown>
                return { ...conv, state }
            } catch {
                return fallback(conv, entry)
            }
        }

        case 'MESSAGES_SNAPSHOT':
            return applyMessagesSnapshot(conv, entry)

        // ----- custom --------------------------------------------------------------
        case 'CUSTOM':
            return applyCustom(conv, entry, plugins)

        default:
            // RAW and anything the protocol adds later: visible, never dropped.
            return fallback(conv, entry as AguiEvent)
    }
}

function lastTextMessageId(conv: Conversation): string | null {
    for (let i = conv.items.length - 1; i >= 0; i--) {
        const item = conv.items[i]
        if (item.kind === 'text') return item.messageId
    }
    return null
}

function interruptsOf(event: RunFinishedEvent): RunInterrupt[] {
    if (event.outcome?.type !== 'interrupt') return []
    return event.outcome.interrupts ?? []
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function applyInterrupt(
    conv: Conversation,
    interrupt: RunInterrupt
): Conversation {
    const meta = interrupt.metadata ?? {}
    if (interrupt.reason === 'escalation') {
        const payload = meta as EscalationPayload
        return appendItem(conv, {
            kind: 'escalation',
            key: seqKey(conv, 'escalation'),
            reason: payload.reason ?? interrupt.message ?? 'escalation',
            queue: payload.target?.queue ?? null,
            skill: payload.target?.skill ?? null,
            priority: payload.priority ?? null,
            summary: payload.summary ?? null,
        })
    }
    const confirmationId = interrupt.id ?? interrupt.toolCallId ?? ''
    // Questions for the user: the same card lifecycle, answered with a form instead of run/don't run.
    // A questionnaire with no readable question falls back to a plain confirmation card.
    const questionnaire = interrupt.reason === QUESTIONNAIRE_REASON ? readQuestionnaire(meta.questionnaire) : null
    // Any other interrupt is a tool-confirmation request.
    const raised: ConfirmationItem = questionnaire
        ? {
              kind: 'confirmation',
              key: confirmationKey(confirmationId),
              confirmationId,
              ...(interrupt.toolCallId && { toolCallId: interrupt.toolCallId }),
              toolName: 'questionnaire',
              description: questionnaire.title ?? interrupt.message ?? '',
              args: {},
              questionnaire,
              decision: 'pending',
          }
        : {
              kind: 'confirmation',
              key: confirmationKey(confirmationId),
              confirmationId,
              ...(interrupt.toolCallId && { toolCallId: interrupt.toolCallId }),
              toolName: String(meta.tool_name ?? 'unknown_tool'),
              description: String(meta.tool_description ?? interrupt.message ?? ''),
              args: isRecord(meta.arguments) ? meta.arguments : {},
              ...(isRecord(meta.details) && { details: meta.details }),
              decision: 'pending',
          }
    // Without an id there is nothing to match a later raise against: every such card is its own.
    if (confirmationId === '') return appendItem(conv, { ...raised, key: seqKey(conv, 'confirmation') })
    const index = conv.byKey[raised.key]
    if (index === undefined) return appendItem(conv, raised)
    // A later run may raise an id still awaiting its answer (an undecided call carried past a
    // resume): that is the same question, so the one card is updated rather than duplicated.
    if ((conv.items[index] as ConfirmationItem).decision === 'pending') return replaceItem(conv, index, raised)
    // An id raised again after it was answered is a new question — confirmation ids are
    // deterministic over the call, so a declined call the user later asks for again comes back
    // under the same id. The answered card keeps its place and decision under a retired key; the
    // id's key moves to a new pending card the user can answer.
    return appendItem(retireItem(conv, index, `${raised.key}@${index}`), raised)
}

/**
 * A questionnaire's metadata as the card renders it, or `null` when it holds no usable question.
 * Read like any stored payload: a malformed question is dropped, never allowed to fail the fold.
 */
function readQuestionnaire(value: unknown): Questionnaire | null {
    if (!isRecord(value) || !Array.isArray(value.questions)) return null
    const questions = value.questions.flatMap((question) => {
        if (!isRecord(question) || typeof question.id !== 'string' || typeof question.question !== 'string') return []
        const options = Array.isArray(question.options)
            ? question.options.filter((option): option is string => typeof option === 'string')
            : []
        return [
            {
                id: question.id,
                question: question.question,
                options,
                multiple: question.multiple === true && options.length > 0,
                ...(typeof question.hint === 'string' && question.hint !== '' && { hint: question.hint }),
            },
        ]
    })
    if (questions.length === 0) return null
    return { title: typeof value.title === 'string' && value.title !== '' ? value.title : null, questions }
}

/**
 * A questionnaire card's answers, read from its `ask_user` call's result — the record a replay has of
 * them: the resume that carried them is not stored, and its decisions record keeps no answer. The
 * result lists `{id, selected?, text?}` per question; it becomes the card's `answer` in the resume
 * payload's own shape. The answer given live (`CONFIRMATION_RESPONSE`) is kept when present.
 */
function withQuestionnaireAnswer(conv: Conversation, toolCallId: string, content: unknown): Conversation {
    const index = conv.byKey[confirmationKey(toolCallId)]
    const card = index === undefined ? undefined : (conv.items[index] as ConfirmationItem)
    if (!card?.questionnaire || card.answer) return conv
    let result: unknown = content
    if (typeof content === 'string') {
        try {
            result = JSON.parse(content)
        } catch {
            return conv
        }
    }
    if (!isRecord(result) || !Array.isArray(result.answers)) return conv
    const answer: QuestionnaireAnswer = {}
    for (const row of result.answers) {
        if (!isRecord(row) || typeof row.id !== 'string') continue
        const selected = Array.isArray(row.selected)
            ? row.selected.filter((value): value is string => typeof value === 'string')
            : []
        const question = card.questionnaire.questions.find((q) => q.id === row.id)
        if (selected.length > 0) answer[row.id] = question?.multiple ? selected : selected[0]
        if (typeof row.text === 'string' && row.text.trim() !== '') answer[`${row.id}_other`] = row.text
    }
    return Object.keys(answer).length > 0 ? replaceItem(conv, index!, { ...card, answer }) : conv
}

/** Move the item at `index` to a new key, freeing its old one for a newer item. */
function retireItem(conv: Conversation, index: number, key: string): Conversation {
    const items = conv.items.slice()
    const byKey = { ...conv.byKey }
    delete byKey[items[index].key]
    items[index] = { ...items[index], key }
    byKey[key] = index
    return { ...conv, items, byKey }
}

/** Mark one confirmation card answered; leave `awaiting-confirmation` once none is pending. */
function decideConfirmation(
    conv: Conversation,
    confirmationId: string,
    decision: Exclude<ConfirmationDecision, 'pending'>,
    {
        queued = false,
        edited = false,
        answer,
    }: { queued?: boolean; edited?: boolean; answer?: QuestionnaireAnswer } = {}
): Conversation {
    const next = patchItem<ConfirmationItem>(
        conv,
        confirmationKey(confirmationId),
        (item) => ({
            ...item,
            decision,
            ...(queued ? { queued } : {}),
            ...(edited ? { edited } : {}),
            ...(answer ? { answer } : {}),
        })
    )
    return {
        ...next,
        status: next.status === 'awaiting-confirmation' && !hasPendingConfirmation(next)
            ? 'idle'
            : next.status,
    }
}

function applyActivitySnapshot(
    conv: Conversation,
    event: ActivitySnapshotEvent
): Conversation {
    const activityType = event.activityType ?? 'ACTIVITY'
    const activityId = event.messageId ?? activityType
    if (activityType === 'PLAN' && event.content?.tasks) {
        const tasks = event.content.tasks
        return upsertItem<PlanItem>(
            conv,
            planKey(activityId),
            () => ({
                kind: 'plan',
                key: planKey(activityId),
                activityId,
                tasks,
            }),
            (item) => ({ ...item, tasks })
        )
    }
    if (activityType === 'SUBAGENTS' && event.content?.subagents) {
        const rows = event.content.subagents
        return upsertItem<SubagentsItem>(
            conv,
            subagentsKey(activityId),
            () => ({
                kind: 'subagents',
                key: subagentsKey(activityId),
                activityId,
                rows,
            }),
            (item) => ({ ...item, rows })
        )
    }
    const key = `activity:${activityId}`
    return upsertItem<ActivityItem>(
        conv,
        key,
        () => ({
            kind: 'activity',
            key,
            activityId,
            activityType,
            content: event.content ?? null,
        }),
        (item) => ({ ...item, content: event.content ?? null })
    )
}

function applyActivityDelta(
    conv: Conversation,
    event: ActivityDeltaEvent
): Conversation {
    const activityId = event.messageId ?? event.activityType ?? null
    if (activityId === null || !event.patch) return fallback(conv, event)
    const planIndex = conv.byKey[planKey(activityId)]
    const subagentsIndex = conv.byKey[subagentsKey(activityId)]
    const activityIndex = conv.byKey[`activity:${activityId}`]
    try {
        if (planIndex !== undefined) {
            const item = conv.items[planIndex] as PlanItem
            const patched = applyJsonPatch({ tasks: item.tasks }, event.patch) as {
                tasks?: PlanTask[]
            }
            return replaceItem(conv, planIndex, {
                ...item,
                tasks: patched.tasks ?? [],
            })
        }
        if (subagentsIndex !== undefined) {
            const item = conv.items[subagentsIndex] as SubagentsItem
            const patched = applyJsonPatch(
                { subagents: item.rows },
                event.patch
            ) as { subagents?: SubagentRow[] }
            return replaceItem(conv, subagentsIndex, {
                ...item,
                rows: patched.subagents ?? [],
            })
        }
        if (activityIndex !== undefined) {
            const item = conv.items[activityIndex] as ActivityItem
            return replaceItem(conv, activityIndex, {
                ...item,
                content: applyJsonPatch(item.content ?? {}, event.patch),
            })
        }
    } catch {
        // fall through to the visible fallback
    }
    return fallback(conv, event)
}

/**
 * MESSAGES_SNAPSHOT is the server's canonical chat history (used for replay /
 * restore): it rebuilds the message timeline, dropping items that messages
 * subsume (text, user, tool) and keeping everything else in place.
 */
function applyMessagesSnapshot(
    conv: Conversation,
    event: MessagesSnapshotEvent
): Conversation {
    const kept = conv.items.filter(
        (item) =>
            item.kind !== 'user' && item.kind !== 'text' && item.kind !== 'tool'
    )
    const rebuilt: TimelineItem[] = []
    for (const message of event.messages ?? []) {
        rebuilt.push(...itemsOfMessage(message, rebuilt.length))
    }
    const items = [...rebuilt, ...kept]
    const byKey: Record<string, number> = {}
    items.forEach((item, index) => {
        byKey[item.key] = index
    })
    return { ...conv, items, byKey }
}

function itemsOfMessage(message: AguiMessage, seq: number): TimelineItem[] {
    const id = message.id ?? `snapshot-${seq}`
    const stored = message.id !== undefined
    const content = typeof message.content === 'string' ? message.content : ''
    switch (message.role) {
        case 'user':
            return [{ kind: 'user', key: `user:${id}`, id, text: content, ...(stored ? {} : { stored: false }) }]
        case 'assistant': {
            const items: TimelineItem[] = []
            if (content) {
                items.push({
                    kind: 'text',
                    key: textKey(id),
                    messageId: id,
                    text: content,
                    streaming: false,
                })
            }
            for (const call of message.toolCalls ?? []) {
                const toolCallId = call.id ?? `${id}-tool`
                items.push({
                    kind: 'tool',
                    key: toolKey(toolCallId),
                    toolCallId,
                    name: call.function?.name ?? 'tool',
                    args: call.function?.arguments ?? '',
                    result: null,
                    phase: 'complete',
                })
            }
            return items
        }
        case 'tool': {
            // A tool result message: no standalone item (folded into the call
            // by key when present), but keep it visible if the call is unknown.
            return message.toolCallId
                ? []
                : [
                      {
                          kind: 'event',
                          key: `event:snapshot-${seq}`,
                          event: {
                              type: 'MESSAGES_SNAPSHOT',
                              messages: [message],
                          },
                      },
                  ]
        }
        default:
            return [] // system/developer messages are not rendered
    }
}

function applyCustom(
    conv: Conversation,
    event: CustomEvent,
    plugins?: readonly EventPlugin[]
): Conversation {
    const value = (event.value ?? {}) as Record<string, unknown>
    switch (event.name) {
        case RAGBITS_CUSTOM.subagent:
            return applySubagent(conv, value as SubagentPayload, event, plugins)

        case RAGBITS_CUSTOM.documentSource: {
            if (
                typeof value.id !== 'string' || !value.id.trim() ||
                typeof value.messageId !== 'string' || !value.messageId.trim() ||
                typeof value.title !== 'string' || !value.title.trim() ||
                (value.metadata !== undefined &&
                    (value.metadata === null || typeof value.metadata !== 'object' || Array.isArray(value.metadata)))
            ) {
                // Keep malformed wire data visible to the event renderer.
                return appendItem(conv, { kind: 'event', key: seqKey(conv, 'event'), event })
            }
            const source: DocumentSourceItem = {
                kind: 'document_source',
                key: `document-source:${JSON.stringify([value.messageId, value.id])}`,
                id: value.id,
                messageId: value.messageId,
                title: value.title,
                ...(value.metadata !== undefined && { metadata: value.metadata as Record<string, unknown> }),
            }
            return upsertItem(conv, source.key, () => source, () => source)
        }
        case RAGBITS_CUSTOM.reference: {
            const payload = value as ReferencePayload
            return appendItem(conv, {
                kind: 'reference',
                key: seqKey(conv, 'ref'),
                title: payload.title ?? 'Reference',
                content: payload.content ?? '',
                url: payload.url ?? null,
            })
        }

        case RAGBITS_CUSTOM.toolDisplay: {
            // Only a call that exists is named: a display for no call (one never started, or
            // dropped by a snapshot) would otherwise be a call that runs forever.
            const payload = value as ToolDisplayPayload
            const toolCallId = payload.toolCallId
            if (typeof toolCallId !== 'string' || toolCallId === '') return conv
            return patchItem<ToolItem>(conv, toolKey(toolCallId), (item) => ({
                ...item,
                ...(typeof payload.label === 'string' && payload.label !== '' && { label: payload.label }),
                ...(typeof payload.detail === 'string' && payload.detail !== '' && { detail: payload.detail }),
                ...(typeof payload.failed === 'boolean' && { failed: payload.failed }),
                ...(typeof payload.parentToolCallId === 'string' &&
                    payload.parentToolCallId !== '' &&
                    payload.parentToolCallId !== toolCallId && { parentToolCallId: payload.parentToolCallId }),
            }))
        }

        case RESUME_DECISIONS_EVENT: {
            // Log-only and written by the runtime, but read like any stored payload: a malformed
            // record is skipped rather than allowed to fail the whole fold.
            const decisions = (value as ResumeDecisionsPayload).decisions
            if (!Array.isArray(decisions)) return conv
            return decisions.reduce(
                (next, decision) =>
                    typeof decision?.interrupt_id === 'string' && typeof decision.approved === 'boolean'
                        ? decideConfirmation(
                              next,
                              decision.interrupt_id,
                              // An answered question approves nothing, so `approved` is false — and
                              // it is not a decline (ADR 0205).
                              decision.answered === true ? 'answered' : decision.approved ? 'confirmed' : 'declined',
                              { edited: decision.edited === true && decision.approved }
                          )
                        : next,
                conv
            )
        }

        // Turn admission notes: state for the pending row and the turn notice, never a timeline
        // block — a malformed one is dropped rather than shown as an unknown event.
        case TURN_WAITING_EVENT: {
            const reason = (value as TurnWaitingPayload).reason
            return typeof reason === 'string' && reason !== '' ? { ...conv, waitingReason: reason } : conv
        }

        case TURN_NOT_SAVED_EVENT: {
            const message = (value as TurnNotSavedPayload).message
            return typeof message === 'string' && message !== '' ? { ...conv, turnNotSaved: message } : conv
        }

        case RAGBITS_CUSTOM.usage: {
            const payload = value as UsagePayload
            return { ...conv, usage: payload.usage ?? null }
        }

        case RAGBITS_CUSTOM.contextUsage: {
            const contextUsage = contextUsageOf(value as ContextUsagePayload)
            return contextUsage ? { ...conv, contextUsage } : fallback(conv, event)
        }

        case RAGBITS_CUSTOM.compaction:
            return applyCompaction(conv, value as CompactionPayload, event)

        case RAGBITS_CUSTOM.followupMessages: {
            const payload = value as FollowupMessagesPayload
            return { ...conv, followups: payload.messages ?? [] }
        }

        case RAGBITS_CUSTOM.conversationSummary: {
            const summary = (value as { summary?: unknown }).summary
            return typeof summary === 'string'
                ? { ...conv, title: summary }
                : fallback(conv, event)
        }

        case RAGBITS_CUSTOM.image: {
            const payload = value as ImagePayload
            if (!payload.url) return fallback(conv, event)
            return appendItem(conv, {
                kind: 'image',
                key: seqKey(conv, 'img'),
                id: payload.id ?? seqKey(conv, 'img'),
                url: payload.url,
            })
        }

        case RAGBITS_CUSTOM.artifact: {
            const payload = value as ArtifactPayload
            if (!payload.url) return fallback(conv, event)
            const key = seqKey(conv, 'artifact')
            return appendItem(conv, {
                kind: 'artifact',
                key,
                id: payload.id ?? key,
                name: payload.name ?? 'artifact',
                mimeType: payload.mimeType ?? 'application/octet-stream',
                url: payload.url,
            })
        }

        case RAGBITS_CUSTOM.annotations: {
            const payload = value as AnnotationsPayload
            const annotations = payload.annotations ?? {}
            if (Object.keys(annotations).length === 0) return fallback(conv, event)
            return appendItem(conv, {
                kind: 'annotations',
                key: seqKey(conv, 'annot'),
                annotations,
            })
        }

        default:
            // Unknown custom events stay visible as labeled cards. Register an
            // EventPlugin to fold application-specific names into richer items.
            return fallback(conv, event)
    }
}

/**
 * Fold one `ragbits.subagent` envelope: the item for its run (appended where its first envelope
 * landed), with the inner event folded into the run's own conversation by this same reducer and
 * the same plugins — the inner run is a conversation like any other, so a nested envelope folds
 * recursively. Start metadata comes from the `RUN_STARTED` envelope; the status follows the inner
 * lifecycle. An envelope with no run id or no event, or one carrying a client-local entry type,
 * stays visible as an event.
 */
function applySubagent(
    conv: Conversation,
    payload: SubagentPayload,
    event: CustomEvent,
    plugins?: readonly EventPlugin[]
): Conversation {
    const { runId, name } = payload
    const inner = payload.event as unknown
    if (
        typeof runId !== 'string' || runId === '' ||
        !isRecord(inner) || typeof inner.type !== 'string' || LOCAL_ENTRY_TYPES.has(inner.type)
    ) {
        return fallback(conv, event)
    }
    const innerEvent = inner as unknown as AguiEvent
    const key = subagentKey(runId)
    const named = typeof name === 'string' && name !== '' ? name : null
    const text = (value: unknown): string | null =>
        typeof value === 'string' && value !== '' ? value : null
    return upsertItem<SubagentItem>(
        conv,
        key,
        () => ({
            kind: 'subagent',
            key,
            runId,
            name: named ?? 'sub-agent',
            label: null,
            framework: null,
            parentToolCallId: null,
            input: null,
            status: 'running',
            output: undefined,
            error: null,
            conversation: emptyConversation(),
        }),
        (item) => {
            const next: SubagentItem = {
                ...item,
                ...(named !== null && { name: named }),
                conversation: reduceEntry(item.conversation, innerEvent, plugins),
            }
            switch (innerEvent.type) {
                case 'RUN_STARTED':
                    return {
                        ...next,
                        label: text(payload.label) ?? next.label,
                        framework: text(payload.framework) ?? next.framework,
                        parentToolCallId: text(payload.parentToolCallId) ?? next.parentToolCallId,
                        input: payload.input !== undefined ? payload.input : next.input,
                    }
                case 'RUN_FINISHED':
                    return { ...next, status: 'completed', output: innerEvent.result, error: null }
                case 'RUN_ERROR':
                    return {
                        ...next,
                        status: 'failed',
                        error: text(innerEvent.message) ?? 'Sub-agent run failed',
                    }
                default:
                    return next
            }
        }
    )
}

const isCount = (value: unknown): value is number =>
    typeof value === 'number' && Number.isFinite(value) && value >= 0

/** A gauge reading, or null when the payload is not one (it then stays visible as an event). */
function contextUsageOf(payload: ContextUsagePayload): ContextUsage | null {
    const { used_tokens, budget_tokens, window_tokens } = payload
    if (!isCount(used_tokens) || !isCount(budget_tokens) || budget_tokens === 0) return null
    return {
        usedTokens: used_tokens,
        budgetTokens: budget_tokens,
        windowTokens: isCount(window_tokens) ? window_tokens : budget_tokens,
        resolved: payload.resolved !== false,
    }
}

/** The newest compaction item, when it is in one of `phases`. */
function openCompactionIndex(
    conv: Conversation,
    phases: readonly CompactionPhase[]
): number | undefined {
    for (let i = conv.items.length - 1; i >= 0; i--) {
        const item = conv.items[i]
        if (item.kind === 'compaction') return phases.includes(item.phase) ? i : undefined
    }
    return undefined
}

/**
 * `started` opens a compaction item where the timeline stands; `done` settles the newest one that
 * has not finished, so the status turns into the divider in place. A `done` with no `started`
 * before it still gets its divider.
 */
function applyCompaction(
    conv: Conversation,
    payload: CompactionPayload,
    event: CustomEvent
): Conversation {
    const reason: CompactionReason = payload.reason === 'manual' ? 'manual' : 'auto'
    if (payload.phase === 'started') {
        const running = openCompactionIndex(conv, ['running'])
        return running === undefined ? appendItem(conv, openCompaction(conv, reason)) : conv
    }
    const unsettled = openCompactionIndex(conv, ['running', 'interrupted'])
    if (payload.phase !== 'done') return fallback(conv, event)
    const settle = (item: CompactionItem): CompactionItem => ({
        ...item,
        phase: 'done',
        reason,
        beforeTokens: isCount(payload.before_tokens) ? payload.before_tokens : null,
        afterTokens: isCount(payload.after_tokens) ? payload.after_tokens : null,
        summary: typeof payload.summary === 'string' && payload.summary !== '' ? payload.summary : null,
        prepared: payload.prepared === true,
    })
    if (unsettled !== undefined) {
        return replaceItem(conv, unsettled, settle(conv.items[unsettled] as CompactionItem))
    }
    return appendItem(conv, settle(openCompaction(conv, reason)))
}

function openCompaction(conv: Conversation, reason: CompactionReason): CompactionItem {
    return {
        kind: 'compaction',
        key: seqKey(conv, 'compaction'),
        phase: 'running',
        reason,
        beforeTokens: null,
        afterTokens: null,
        summary: null,
        prepared: false,
    }
}

// ---------------------------------------------------------------------------
// Derived helpers
// ---------------------------------------------------------------------------

/**
 * A user message's wire `content`: plain text, or multimodal parts when files are attached. The
 * inline base64 `data` (just-sent) or `/blobs/{id}` `url` (replayed) rides along so the trailing
 * message carries the bytes/reference the backend needs (ADR 0011, ADR 0005).
 */
function userContent(
    text: string,
    attachments?: UserAttachment[]
): string | AguiContentPart[] {
    if (!attachments?.length) return text
    const parts: AguiContentPart[] = [{ type: 'text', text }]
    for (const att of attachments) {
        const source =
            att.data !== undefined
                ? { type: 'data' as const, value: att.data, mimeType: att.mimeType }
                : { type: 'url' as const, value: att.url ?? '', mimeType: att.mimeType }
        parts.push({ type: att.kind, source, metadata: { name: att.name } })
    }
    return parts
}

/** Chat history for the next RunAgentInput, derived from the conversation. */
export function messagesOfConversation(conv: Conversation): AguiMessage[] {
    // Attachment bytes ride only the trailing user message: the backend consumes uploads from that
    // message alone (ADR 0005), so carrying the (base64) data on earlier messages would resend
    // every prior upload on every turn for nothing. Send earlier user messages as plain text.
    let lastUserIndex = -1
    for (let i = 0; i < conv.items.length; i++) {
        if (conv.items[i].kind === 'user') lastUserIndex = i
    }
    const messages: AguiMessage[] = []
    for (let i = 0; i < conv.items.length; i++) {
        const item = conv.items[i]
        if (item.kind === 'user') {
            const attachments = i === lastUserIndex ? item.attachments : undefined
            messages.push({
                id: item.id,
                role: 'user',
                content: userContent(item.text, attachments),
            })
        } else if (item.kind === 'text' && item.text) {
            messages.push({
                id: item.messageId,
                role: 'assistant',
                content: item.text,
            })
        }
    }
    return messages
}

/** The held answers go out with the one that completes the batch (ADR 0217): no card waits any more. */
function withQueuedAnswersSent(conv: Conversation): Conversation {
    if (!conv.items.some((item) => item.kind === 'confirmation' && item.queued)) return conv
    return {
        ...conv,
        items: conv.items.map((item) =>
            item.kind === 'confirmation' && item.queued ? { ...item, queued: false } : item
        ),
    }
}

/** A message sent past the pending cards leaves them unanswerable: they are skipped (ADR 0217). */
function withPendingSkipped(conv: Conversation): Conversation {
    if (!hasPendingConfirmation(conv)) return conv
    return {
        ...conv,
        items: conv.items.map((item) =>
            item.kind === 'confirmation' && item.decision === 'pending' ? { ...item, decision: 'skipped' } : item
        ),
        status: conv.status === 'awaiting-confirmation' ? 'idle' : conv.status,
    }
}

/**
 * The sub-agent run `runId`, wherever it is: at the top of `items` or nested in the run of a
 * sub-agent that called it. Null when none is.
 */
export function findSubagent(items: readonly TimelineItem[], runId: string): SubagentItem | null {
    for (const item of items) {
        if (item.kind !== 'subagent') continue
        if (item.runId === runId) return item
        const nested = findSubagent(item.conversation.items, runId)
        if (nested) return nested
    }
    return null
}

/** The sub-agents the latest turn called directly: the top-level ones after the last user item. */
export function subagentsOfLatestTurn(items: readonly TimelineItem[]): SubagentItem[] {
    let start = 0
    for (let i = items.length - 1; i >= 0; i--) {
        if (items[i].kind === 'user') {
            start = i + 1
            break
        }
    }
    return items.slice(start).filter((item): item is SubagentItem => item.kind === 'subagent')
}

/** Pending confirmations (the ones the user still has to answer). */
export function pendingConfirmations(conv: Conversation): ConfirmationItem[] {
    return conv.items.filter(
        (item): item is ConfirmationItem =>
            item.kind === 'confirmation' && item.decision === 'pending'
    )
}

/**
 * Merge adjacent streaming deltas that target the same item so a whole flush
 * batch reduces in O(items) instead of O(deltas). Pure; the canonical log
 * keeps the original un-coalesced entries.
 */
export function coalesceEntries(entries: readonly LogEntry[]): LogEntry[] {
    const out: LogEntry[] = []
    for (const entry of entries) {
        const prev = out[out.length - 1]
        const merged = prev !== undefined ? mergedDeltas(prev, entry) : null
        if (merged !== null) {
            out[out.length - 1] = merged
            continue
        }
        out.push(entry)
    }
    return out
}

/** `prev` and `entry` as one entry when they are deltas to the same item, else null. A sub-agent
 *  streams its tokens inside envelopes, so two envelopes of one run merge when their inner events
 *  would — otherwise every inner token would cost the whole fold a path copy. */
function mergedDeltas(prev: LogEntry, entry: LogEntry): LogEntry | null {
    if (
        entry.type === prev.type &&
        'delta' in entry &&
        'delta' in prev &&
        (entry.type === 'TEXT_MESSAGE_CONTENT' ||
            entry.type === 'REASONING_MESSAGE_CONTENT' ||
            entry.type === 'THINKING_TEXT_MESSAGE_CONTENT' ||
            entry.type === 'TOOL_CALL_ARGS') &&
        sameTarget(prev, entry)
    ) {
        return { ...prev, delta: (prev.delta ?? '') + (entry.delta ?? '') } as LogEntry
    }
    if (
        prev.type === 'CUSTOM' && entry.type === 'CUSTOM' &&
        prev.name === RAGBITS_CUSTOM.subagent && entry.name === RAGBITS_CUSTOM.subagent &&
        isRecord(prev.value) && isRecord(entry.value) &&
        typeof prev.value.runId === 'string' && prev.value.runId === entry.value.runId &&
        isRecord(prev.value.event) && isRecord(entry.value.event)
    ) {
        const inner = mergedDeltas(prev.value.event as unknown as LogEntry, entry.value.event as unknown as LogEntry)
        return inner === null ? null : { ...prev, value: { ...prev.value, event: inner } }
    }
    return null
}

function sameTarget(a: LogEntry, b: LogEntry): boolean {
    const ids = (entry: LogEntry) =>
        entry as { messageId?: string; toolCallId?: string }
    return (
        ids(a).messageId === ids(b).messageId &&
        ids(a).toolCallId === ids(b).toolCallId
    )
}
