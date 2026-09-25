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
    INPUT_REFUSAL_CODES,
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
    UserMessageEntry,
} from './reducer'

export type ConnectionState = 'idle' | 'streaming'

/**
 * How far the turn in flight has got, for a UI that has to say what it is waiting for.
 *
 * `connection` answers "is a run open", which is what the composer needs and nothing more. It
 * cannot distinguish the two waits a user actually sits through, and both are long enough to
 * read as a frozen page:
 *
 *   - `waiting` — sent and accepted, nothing produced yet. Dominated by the model's time to
 *     first token, so it is seconds on every turn and not something the client can shorten.
 *   - `finishing` — the reply is complete (`RUN_FINISHED`) but the stream is still open while
 *     the server commits the turn and runs its post-turn work. The conversation stays gated
 *     for that window, so the composer must stay blocked — `finishing` is what lets the UI
 *     say so instead of showing a Stop button for a reply that already finished.
 */
export type TurnPhase = 'idle' | 'waiting' | 'responding' | 'finishing'

/** Entries that say a turn ended — the reply is whatever it is going to be. */
const TERMINAL_ENTRIES = new Set(['RUN_FINISHED', 'RUN_ERROR', 'RUN_CANCELLED'])

/**
 * Entries that are turn bookkeeping rather than the agent producing something.
 *
 * A denylist, not an allowlist of output: an event type nobody has taught this rule about
 * should end the wait early (the spinner clears a beat sooner than it might have) rather than
 * leave it up forever over output the user can already see.
 */
const NON_OUTPUT_ENTRIES = new Set([
    'RUN_STARTED',
    'USER_MESSAGE',
    'CONFIRMATION_RESPONSE',
])

/** The phase `entries` leave the turn in, or null when none of them say anything about it. */
function phaseAfter(entries: readonly LogEntry[]): TurnPhase | null {
    let phase: TurnPhase | null = null
    for (const entry of entries) {
        if (TERMINAL_ENTRIES.has(entry.type)) phase = 'finishing'
        else if (!NON_OUTPUT_ENTRIES.has(entry.type)) phase = 'responding'
    }
    return phase
}

/**
 * A message the server refused, handed back to whoever can put it in front of the writer again.
 *
 * `taken` says whether the composer has actually accepted it. It is tracked here rather than
 * inferred from `refusedDraft === null`, because "never set" is a reachable state — a refusal whose
 * optimistic entry has already left the log retracts nothing — and a notice must not claim the text
 * is back in the composer when there is no text anywhere (ADR 0056).
 */
export interface RefusedDraft {
    text: string
    attachments?: UserAttachment[]
    taken: boolean
}

export interface ChatState {
    conversation: Conversation
    log: readonly LogEntry[]
    connection: ConnectionState
    /** How far the turn in flight has got; `idle` whenever `connection` is. */
    phase: TurnPhase
    /** The last refused message, or null when nothing is waiting to go back to the composer. */
    refusedDraft: RefusedDraft | null
}

export interface ChatStoreConfig {
    /** AG-UI run endpoint, e.g. `http://localhost:8100/agui`. */
    url: string
    headers?: Record<string, string>
    /** Client metadata evaluated before each send/resume; never trusted identity or authorization. */
    getForwardedProps?: () => Record<string, unknown>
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

/**
 * Whether this entry is the server refusing a turn before it started.
 *
 * Busy and input-validation refusals retract. `not_found` is deliberately excluded even though it too means
 * nothing was stored: handing that text back would invite the writer to re-send it into a
 * conversation they may not write to, which fails identically the second time (ADR 0056).
 */
const isRefusal = (entry: LogEntry): boolean =>
    entry.type === 'RUN_ERROR' && (entry.code === 'conversation_busy' || (entry.code !== undefined && INPUT_REFUSAL_CODES.has(entry.code)))

export class ChatStore {
    private readonly config: Required<Pick<ChatStoreConfig, 'url'>> &
        ChatStoreConfig
    private readonly listeners = new Set<() => void>()

    private log: LogEntry[] = []
    private conversation: Conversation = emptyConversation()
    private connection: ConnectionState = 'idle'
    private phase: TurnPhase = 'idle'
    private snapshot: ChatState

    private buffer: LogEntry[] = []
    private flushTimer: ReturnType<typeof setTimeout> | null = null
    private cancelRun: (() => void) | null = null

    /** The id of the optimistic USER_MESSAGE for the turn now in flight, or null once the server
     *  has accepted it (RUN_STARTED) — after that the turn happened, and a later error is not a
     *  refusal of this message. */
    private pendingSendId: string | null = null
    private refusedDraft: RefusedDraft | null = null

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
        this.afterFold(entries)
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
        this.afterFold(entries)
        return true
    }

    /**
     * The send-bookkeeping both fold paths share.
     *
     * Called from `append` as well as `drainBuffer`: a refusal reaches the log through either — the
     * transport-error path appends directly — and hooking only the buffered one would leave the
     * retraction firing for some refusals and not others.
     */
    private afterFold(entries: readonly LogEntry[]): void {
        // The server accepted the turn, so the message it carried is the server's record too —
        // whatever happens next is a failure of a turn that ran, not a refusal of a message that
        // never left.
        if (entries.some((entry) => entry.type === 'RUN_STARTED')) {
            this.pendingSendId = null
        }
        // Assigned, not published: both callers publish immediately after folding.
        const phase = phaseAfter(entries)
        if (phase !== null) this.phase = phase
        if (entries.some(isRefusal)) this.retractRefusedSend()
    }

    /**
     * Take back the message a pre-run refusal rejected, and keep it for the composer.
     *
     * Located **by the id `sendMessage` minted**, never by position: a write-shared conversation has
     * more than one author, so "the last USER_MESSAGE" is not reliably this writer's, and retracting
     * the wrong one would pull someone else's text into this composer. If the id is not in the log —
     * a reload landed while the send was in flight — nothing is retracted and no draft is offered,
     * because there is then no text anywhere to make a claim about.
     */
    private retractRefusedSend(): void {
        const id = this.pendingSendId
        this.pendingSendId = null
        if (id === null) return
        const isOwnSend = (entry: LogEntry): entry is UserMessageEntry =>
            entry.type === 'USER_MESSAGE' && entry.id === id
        // `find` (not `findIndex`) so the predicate's narrowing survives into the value: indexing
        // back into the array would hand back a bare LogEntry and need a cast to read `content`.
        const refused = this.log.find(isOwnSend)
        if (refused === undefined) return
        this.log.splice(this.log.indexOf(refused), 1)
        // A whole-log refold rather than an inverse of the fold: removing an entry has no delta
        // form, and this runs once per refusal.
        this.conversation = foldLog(this.log, undefined, this.plugins)
        this.refusedDraft = {
            text: refused.content,
            ...(refused.attachments?.length
                ? { attachments: refused.attachments }
                : {}),
            taken: false,
        }
    }

    /** Replace the whole log (replay / server-side history restore). */
    loadLog(entries: LogEntry[]): void {
        this.stop()
        // Cleared for the same reason `reset` clears them, and this is the load-bearing half: the
        // entries arriving are usually a *different* conversation, and a draft held from the last
        // one would be offered — and auto-taken into an empty composer — under someone else's
        // transcript. Replaying always folds into a store built for it, so nothing observes this
        // yet; that is exactly why it must not be left to the caller. (An open that finds the
        // conversation still answering adopts that live store instead and never lands here —
        // `ConversationController.liveConversation` — which is why "fresh store per open" is no
        // longer the thing keeping this safe.)
        this.pendingSendId = null
        this.refusedDraft = null
        this.log = [...entries]
        this.conversation = foldLog(this.log, undefined, this.plugins)
        this.publish()
    }

    reset(): void {
        this.stop()
        this.log = []
        this.conversation = emptyConversation()
        this.pendingSendId = null
        this.refusedDraft = null
        this.publish()
    }

    // ----- turns ----------------------------------------------------------------

    /** Send a user message (optionally with uploaded files) and stream the run into the log. */
    sendMessage(text: string, attachments?: UserAttachment[]): void {
        const trimmed = text.trim()
        // An upload with no text is still a real turn; only block a fully empty send.
        if ((trimmed === '' && !attachments?.length) || this.connection === 'streaming') return
        const forwardedProps = this.config.getForwardedProps?.() ?? {}
        const id = newId()
        // Cleared so a previous refusal's draft cannot outlive the send that replaces it.
        this.refusedDraft = null
        this.append([
            {
                type: 'USER_MESSAGE',
                id,
                content: trimmed,
                ...(attachments?.length ? { attachments } : {}),
            },
        ])
        // Held so a refusal can find this exact entry again — set AFTER `append`, deliberately.
        // It used to sit above, which made this line depend on the buffer being empty: `append`
        // drains before folding its own entries, so a RUN_STARTED still buffered would have been
        // folded on the way through and cleared the id that was just set (see `afterFold`), and
        // the next refusal would have retracted nothing. That was unreachable in practice, but
        // only because of an ordering two call sites away. Assigning after `append` removes the
        // dependency rather than documenting it.
        this.pendingSendId = id
        this.startRun(forwardedProps)
    }

    /** The composer has the refused draft; the notice can stop offering it and say where it went. */
    markRefusedDraftTaken(): void {
        if (this.refusedDraft === null || this.refusedDraft.taken) return
        this.refusedDraft = { ...this.refusedDraft, taken: true }
        this.publish()
    }

    /** Answer a pending tool confirmation; resumes the agent run the AG-UI
     *  way — a resume entry addressing the interrupt on the next input. */
    respondToConfirmation(confirmationId: string, confirmed: boolean): void {
        if (this.connection === 'streaming') return
        const forwardedProps = this.config.getForwardedProps?.() ?? {}
        this.append([
            { type: 'CONFIRMATION_RESPONSE', confirmationId, confirmed },
        ])
        this.startRun(forwardedProps, [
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
        // On the send, not on RUN_STARTED: the round trip is short but never zero, and a turn
        // whose first ~100ms show nothing is exactly the gap this phase exists to cover.
        this.phase = 'waiting'
        this.setConnection('streaming')
        const cancel = runAgent(
            this.config.url,
            input,
            {
                onEvent: (event) => this.ingest(event),
                onError: (error) => {
                    this.flushBuffer()
                    this.append([
                        { type: 'RUN_ERROR', message: error.message, ...(error instanceof RunAgentError && [413, 415, 422].includes(error.status ?? 0) ? { code: 'request_rejected' } : {}) },
                    ])
                    // A rejected token surfaces on every send; signal it out-of-band so the widget
                    // can prompt re-auth instead of just showing the raw 401 in the log.
                    if (error instanceof RunAgentError && error.status === 401) {
                        this.config.onAuthError?.()
                    }
                },
                onClose: () => {
                    this.cancelRun = null
                    // Flush before going idle. This ordering used to be load-bearing: `sendMessage`
                    // is unblocked the moment connection is 'idle', and it set `pendingSendId`
                    // before calling `append`, so a RUN_STARTED still sitting in the buffer would
                    // have been folded by that drain and cleared the id — the refused message would
                    // then silently fail to come back. `sendMessage` now assigns after `append`, so
                    // that coupling is gone and this order is merely the sane one: a consumer that
                    // sees 'idle' should already be able to see everything that arrived.
                    this.flushBuffer()
                    this.setConnection('idle')
                },
            },
            { headers: this.config.headers }
        )
        this.cancelRun = cancel
    }

    private setConnection(connection: ConnectionState): void {
        // No run open means no phase: going idle clears it here rather than at each of the three
        // call sites that end a run (stop, the stream closing, dispose).
        const phase = connection === 'idle' ? 'idle' : this.phase
        if (this.connection === connection && this.phase === phase) return
        this.connection = connection
        this.phase = phase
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
            phase: this.phase,
            refusedDraft: this.refusedDraft,
        }
    }
}
