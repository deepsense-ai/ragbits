/**
 * ChatStore — the one place chat state changes.
 *
 * State only ever changes by appending entries to the log and re-folding:
 *
 *   - `append(entries)`  — local entries (user message, confirmation answer,
 *     cancel). Applied and notified synchronously.
 *   - `ingest(event)`    — wire events from a stream. Buffered and flushed in
 *     batches (default every 50 ms), so a token-by-token stream costs one
 *     store notification per flush, not one per token. Deltas are coalesced
 *     before folding; the canonical log keeps the raw entries. The visual
 *     token-by-token smoothing is a render-time concern (useSmoothText in
 *     @ragbits/agui-react), independent of this batch cadence.
 *
 * Subscribers get an immutable `ChatState` snapshot whose identity changes
 * only on flush. React binds to it with `useSyncExternalStore` and selectors.
 */
import { RunAgentError, runAgent } from './client'
import type { AguiEvent } from './events'
import { newId } from './input'
import type { ResumeEntry, RunAgentInput } from './input'
import {
    coalesceEntries,
    emptyConversation,
    foldLog,
    messagesOfConversation,
    reduceEntry,
} from './reducer'
import { planToolPlugin } from './plugins'
import type {
    Conversation,
    EventPlugin,
    LogEntry,
    UserAttachment,
} from './reducer'

export type ConnectionState = 'idle' | 'streaming'

export interface ChatState {
    conversation: Conversation
    log: readonly LogEntry[]
    connection: ConnectionState
}

export interface ChatStoreConfig {
    /** AG-UI run endpoint, e.g. `http://localhost:8100/agui`. */
    url: string
    headers?: Record<string, string>
    /** Stream batch interval; 50 ms keeps renders at ~20/s during streaming. */
    flushIntervalMs?: number
    /** Application event plugins, folded in plugin-first order (see EventPlugin). */
    plugins?: EventPlugin[]
    /** Called when a run fails with HTTP 401 — the host's auth (e.g. an embed token) was rejected.
     *  The RUN_ERROR is still recorded; this is an out-of-band signal so the widget can prompt a
     *  re-auth rather than leaving the user with a cryptic error. */
    onAuthError?: () => void
}

export const DEFAULT_FLUSH_INTERVAL_MS = 50

export class ChatStore {
    private readonly config: Required<Pick<ChatStoreConfig, 'url'>> &
        ChatStoreConfig
    private readonly listeners = new Set<() => void>()

    private log: LogEntry[] = []
    private conversation: Conversation = emptyConversation()
    private connection: ConnectionState = 'idle'
    private snapshot: ChatState

    private buffer: LogEntry[] = []
    private flushTimer: ReturnType<typeof setTimeout> | null = null
    private cancelRun: (() => void) | null = null

    /** The fold pipeline: application plugins first (they may shadow anything), then the core
     *  plan-tool fold — plan-in-a-tool agents are common enough that folding their update_plan
     *  calls into the live plan card is base behaviour, not an opt-in. */
    private readonly plugins: EventPlugin[]

    constructor(config: ChatStoreConfig) {
        this.config = { flushIntervalMs: DEFAULT_FLUSH_INTERVAL_MS, ...config }
        this.plugins = [...(config.plugins ?? []), planToolPlugin()]
        this.snapshot = this.buildSnapshot()
    }

    // ----- reading -----------------------------------------------------------

    getState = (): ChatState => this.snapshot

    subscribe = (listener: () => void): (() => void) => {
        this.listeners.add(listener)
        return () => this.listeners.delete(listener)
    }

    // ----- the mutation API ----------------------------------------------------

    /** Append local entries to the log; applies and notifies synchronously. */
    append(entries: LogEntry[]): void {
        this.drainBuffer() // keep log order == arrival order
        this.log.push(...entries)
        this.conversation = entries.reduce(
            (conv, entry) => reduceEntry(conv, entry, this.plugins),
            this.conversation
        )
        this.publish()
    }

    /** Feed a wire event; buffered, folded in on the next flush tick. */
    ingest(event: AguiEvent): void {
        this.buffer.push(event)
        if (this.flushTimer === null) {
            this.flushTimer = setTimeout(
                () => this.flushBuffer(),
                this.config.flushIntervalMs
            )
        }
    }

    /** Apply everything buffered now (end of stream, local append, tests). */
    flushBuffer(): void {
        if (this.drainBuffer()) this.publish()
    }

    /** Fold buffered events into the conversation; returns whether any were. */
    private drainBuffer(): boolean {
        if (this.flushTimer !== null) {
            clearTimeout(this.flushTimer)
            this.flushTimer = null
        }
        if (this.buffer.length === 0) return false
        const entries = this.buffer
        this.buffer = []
        this.log.push(...entries)
        this.conversation = coalesceEntries(entries).reduce(
            (conv, entry) => reduceEntry(conv, entry, this.plugins),
            this.conversation
        )
        return true
    }

    /** Replace the whole log (replay / server-side history restore). */
    loadLog(entries: LogEntry[]): void {
        this.stop()
        this.log = [...entries]
        this.conversation = foldLog(this.log, undefined, this.plugins)
        this.publish()
    }

    reset(): void {
        this.stop()
        this.log = []
        this.conversation = emptyConversation()
        this.publish()
    }

    // ----- turns ----------------------------------------------------------------

    /** Send a user message (optionally with uploaded files) and stream the run into the log. */
    sendMessage(text: string, attachments?: UserAttachment[]): void {
        const trimmed = text.trim()
        // An upload with no text is still a real turn; only block a fully empty send.
        if ((trimmed === '' && !attachments?.length) || this.connection === 'streaming') return
        this.append([
            {
                type: 'USER_MESSAGE',
                id: newId(),
                content: trimmed,
                ...(attachments?.length ? { attachments } : {}),
            },
        ])
        this.startRun({})
    }

    /** Answer a pending tool confirmation; resumes the agent run the AG-UI
     *  way — a resume entry addressing the interrupt on the next input. */
    respondToConfirmation(confirmationId: string, confirmed: boolean): void {
        if (this.connection === 'streaming') return
        this.append([
            { type: 'CONFIRMATION_RESPONSE', confirmationId, confirmed },
        ])
        this.startRun({}, [
            {
                interruptId: confirmationId,
                status: 'resolved',
                payload: { approved: confirmed },
            },
        ])
    }

    /** Abort the in-flight run, if any. */
    stop(): void {
        if (this.cancelRun !== null) {
            const cancel = this.cancelRun
            this.cancelRun = null
            cancel()
            this.flushBuffer()
            this.append([{ type: 'RUN_CANCELLED' }])
        }
        this.setConnection('idle')
    }

    dispose(): void {
        this.stop()
        this.listeners.clear()
    }

    // ----- internals ---------------------------------------------------------------

    private startRun(
        forwardedProps: Record<string, unknown>,
        resume?: ResumeEntry[]
    ): void {
        const conversation = this.conversation
        const input: RunAgentInput = {
            threadId: conversation.threadId ?? newId(),
            runId: newId(),
            messages: messagesOfConversation(conversation),
            tools: [],
            context: [],
            state: conversation.state ?? {},
            forwardedProps,
            ...(resume ? { resume } : {}),
        }
        this.setConnection('streaming')
        const cancel = runAgent(
            this.config.url,
            input,
            {
                onEvent: (event) => this.ingest(event),
                onError: (error) => {
                    this.flushBuffer()
                    this.append([
                        { type: 'RUN_ERROR', message: error.message },
                    ])
                    // A rejected token surfaces on every send; signal it out-of-band so the widget
                    // can prompt re-auth instead of just showing the raw 401 in the log.
                    if (error instanceof RunAgentError && error.status === 401) {
                        this.config.onAuthError?.()
                    }
                },
                onClose: () => {
                    this.cancelRun = null
                    this.flushBuffer()
                    this.setConnection('idle')
                },
            },
            { headers: this.config.headers }
        )
        this.cancelRun = cancel
    }

    private setConnection(connection: ConnectionState): void {
        if (this.connection === connection) return
        this.connection = connection
        this.publish()
    }

    private publish(): void {
        this.snapshot = this.buildSnapshot()
        for (const listener of this.listeners) listener()
    }

    private buildSnapshot(): ChatState {
        return {
            conversation: this.conversation,
            log: this.log.slice(),
            connection: this.connection,
        }
    }
}
