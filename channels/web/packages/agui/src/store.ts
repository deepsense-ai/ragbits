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
import type { AguiEvent, CompactionPayload, QuestionnaireAnswer } from './events'
import { RAGBITS_CUSTOM, TURN_NOT_SAVED_EVENT, TURN_WAITING_EVENT } from './events'
import { newId } from './input'
import {
    checkedInterruptResponse,
    interruptResponseOf,
    resumePayloadOf,
    type InterruptResponse,
} from './interruptResponse'
import type { ResumeEntry, RunAgentInput } from './input'
import {
    INPUT_REFUSAL_CODES,
    coalesceEntries,
    emptyConversation,
    foldLog,
    messagesOfConversation,
    pendingConfirmations,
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
 *   - `finishing` — the turn has ended (`RUN_FINISHED`, or a terminal error) but the stream is
 *     still open while the server commits the turn and streams its after-reply work (follow-up
 *     suggestions). There is no reply left to stop, so the UI shows no Stop button. After a
 *     `RUN_FINISHED` the writer may send again straight away — see `ChatState.replyFinished`.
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

/**
 * The phase a `ragbits.*` bookkeeping event leaves the turn in: `undefined` for agent output, null
 * for the gauge (it says nothing about the phase), `waiting` after a compaction.
 */
function bookkeepingPhase(entry: LogEntry): TurnPhase | null | undefined {
    if (entry.type !== 'CUSTOM') return undefined
    if (entry.name === RAGBITS_CUSTOM.contextUsage) return null
    // The server's notes about the turn's admission, not agent output: a turn waiting on the
    // previous one's commit is still waiting, and so is one told its predecessor was not saved.
    if (entry.name === TURN_WAITING_EVENT || entry.name === TURN_NOT_SAVED_EVENT) return null
    if (entry.name === RAGBITS_CUSTOM.compaction && (entry.value as CompactionPayload | undefined)?.phase === 'done') {
        return 'waiting'
    }
    return undefined
}

/** The phase `entries` leave the turn in, or null when none of them say anything about it. */
function phaseAfter(entries: readonly LogEntry[]): TurnPhase | null {
    let phase: TurnPhase | null = null
    for (const entry of entries) {
        const bookkeeping = bookkeepingPhase(entry)
        if (TERMINAL_ENTRIES.has(entry.type)) return 'finishing'
        if (bookkeeping !== undefined) phase = bookkeeping ?? phase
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
 * is back in the composer when there is no text anywhere.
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
    /**
     * The open run has delivered its `RUN_FINISHED`: the reply is complete and the server commits
     * it whether or not anyone is still listening, so what remains on the stream is after-reply
     * work only (follow-up suggestions). A send now closes that stream and starts the next turn.
     * False whenever no run is open, and for a run that ended in an error or a cancellation.
     */
    replyFinished: boolean
    /** The last refused message, or null when nothing is waiting to go back to the composer. */
    refusedDraft: RefusedDraft | null
    /**
     * Some of the latest run's cards are answered and wait for the rest, to go out in one resume.
     * A send would drop them, as a resume run carries no new message: it is blocked.
     */
    answersQueued: boolean
}

export interface ChatStoreConfig {
    /** AG-UI run endpoint, e.g. `http://localhost:8100/agui`. */
    url: string
    headers?: Record<string, string>
    /** Client metadata evaluated before each send/resume; never trusted identity or authorization.
     *  `resume` is true when the run answers a confirmation rather than carrying a new message, so
     *  a host can keep what belongs with the user's next message (a selection) for that message. */
    getForwardedProps?: (run: { resume: boolean }) => Record<string, unknown>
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
 * conversation they may not write to, which fails identically the second time.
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
    private replyFinished = false
    private snapshot: ChatState

    private buffer: LogEntry[] = []
    private flushTimer: ReturnType<typeof setTimeout> | null = null
    private cancelRun: (() => void) | null = null

    /** The id of the optimistic USER_MESSAGE for the turn now in flight, or null once the server
     *  has accepted it (RUN_STARTED) — after that the turn happened, and a later error is not a
     *  refusal of this message. */
    private pendingSendId: string | null = null
    /** Answers to the latest run's cards, waiting for the rest of them. */
    private queuedAnswers: ResumeEntry[] = []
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
        // Post-reply suggestions can arrive in the same batch or on a later tick.
        if (phase !== null && this.phase !== 'finishing') this.phase = phase
        // Only a run still open has anything to close early. A terminal error after the reply (the
        // turn was not saved) ends that: the stream is about to close on its own.
        for (const entry of entries) {
            if (entry.type === 'RUN_FINISHED' && this.connection === 'streaming') this.replyFinished = true
            else if (entry.type === 'RUN_ERROR') this.replyFinished = false
        }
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
        // A refresh can reuse the visible store. Fold first so an invalid replay leaves
        // both its current log and any in-flight request intact.
        const log = [...entries]
        const conversation = foldLog(log, undefined, this.plugins)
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
        this.queuedAnswers = []
        this.log = log
        this.conversation = conversation
        this.publish()
    }

    reset(): void {
        this.stop()
        this.log = []
        this.conversation = emptyConversation()
        this.pendingSendId = null
        this.refusedDraft = null
        this.queuedAnswers = []
        this.publish()
    }

    // ----- turns ----------------------------------------------------------------

    /**
     * Send a user message (optionally with uploaded files) and stream the run into the log.
     *
     * Returns whether the message was taken: an empty one is not, nor one sent while a reply is still
     * coming or while answered cards wait for the rest (`answersQueued`). A caller that sends on the
     * person's behalf tries again when the state changes.
     */
    sendMessage(text: string, attachments?: UserAttachment[]): boolean {
        const trimmed = text.trim()
        // An upload with no text is still a real turn; only block a fully empty send.
        if (trimmed === '' && !attachments?.length) return false
        // Answers waiting for the run's other cards would be lost: a resume carries no new message.
        // The rest of the cards are answered first.
        if (this.queuedAnswers.length > 0) return false
        if (this.connection === 'streaming') {
            // A run whose reply is still coming is never interrupted by a send; one whose reply is
            // complete is only streaming after-reply work, and the next turn supersedes it.
            if (!this.replyFinished) return false
            this.closeFinishedRun()
        }
        const forwardedProps = this.config.getForwardedProps?.({ resume: false }) ?? {}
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
        return true
    }

    /** The composer has the refused draft; the notice can stop offering it and say where it went. */
    markRefusedDraftTaken(): void {
        if (this.refusedDraft === null || this.refusedDraft.taken) return
        this.refusedDraft = { ...this.refusedDraft, taken: true }
        this.publish()
    }

    /**
     * Answer a card of the latest run. Pass an `InterruptResponse`: approve or reject a tool call,
     * approve it with edited arguments, or answer a questionnaire. When the run raised several cards,
     * the answers wait until none of them is pending and go out in one resume.
     *
     * The positional form is kept for existing callers: `confirmed` approves or declines,
     * `editedArgs` approves with those arguments instead of the proposed ones (ignored on a
     * decline), and `answer` is a questionnaire's answers (then `confirmed` is ignored).
     * `interruptResponseOf` converts it.
     */
    respondToConfirmation(confirmationId: string, response: InterruptResponse): void
    respondToConfirmation(
        confirmationId: string,
        confirmed: boolean,
        editedArgs?: Record<string, unknown>,
        answer?: QuestionnaireAnswer
    ): void
    respondToConfirmation(
        confirmationId: string,
        responseOrConfirmed: InterruptResponse | boolean,
        editedArgs?: Record<string, unknown>,
        answer?: QuestionnaireAnswer
    ): void {
        const positional = typeof responseOrConfirmed === 'boolean'
        const response = positional
            ? interruptResponseOf(responseOrConfirmed, editedArgs, answer)
            : checkedInterruptResponse(responseOrConfirmed)
        // The positional form records `confirmed` as given, so its log entries are unchanged.
        const confirmed = positional
            ? responseOrConfirmed
            : response.kind === 'approve' || response.kind === 'approveEdited'
        if (this.connection === 'streaming') return
        const card = this.conversation.items.find(
            (item) => item.kind === 'confirmation' && item.confirmationId === confirmationId
        )
        // A card answered once is not answered again.
        if (card?.kind === 'confirmation' && card.decision !== 'pending') return
        // Only the latest run's cards are pending: a message past a card skips it.
        const open = pendingConfirmations(this.conversation)
        const inBatch = open.some((item) => item.confirmationId === confirmationId)
        // A card the conversation does not show is answered on its own, never into a held batch.
        if (!inBatch && this.queuedAnswers.length > 0) return
        const entry: ResumeEntry = {
            interruptId: confirmationId,
            status: 'resolved',
            payload: resumePayloadOf(response),
        }
        const answers = inBatch
            ? [...this.queuedAnswers.filter((queued) => queued.interruptId !== confirmationId), entry]
            : [entry]
        const waiting = inBatch && open.some((item) => item.confirmationId !== confirmationId)
        // Before any change: a host callback that throws leaves the log and the queue as they were.
        const forwardedProps = waiting ? {} : (this.config.getForwardedProps?.({ resume: true }) ?? {})
        if (inBatch) this.queuedAnswers = waiting ? answers : []
        this.append([
            {
                type: 'CONFIRMATION_RESPONSE',
                confirmationId,
                confirmed,
                ...(waiting ? { queued: true } : {}),
                ...(response.kind === 'approveEdited' ? { edited: true } : {}),
                ...(response.kind === 'answer' ? { answer: response.answer } : {}),
            },
        ])
        if (waiting) return
        this.startRun(forwardedProps, answers)
    }

    /** Abort the in-flight run, if any. */
    stop(): void {
        if (this.cancelRun !== null) {
            const cancel = this.cancelRun
            this.cancelRun = null
            cancel()
            // A terminal frame may already be buffered when the writer clicks Stop.
            this.drainBuffer()
            if (this.phase !== 'finishing') this.append([{ type: 'RUN_CANCELLED' }])
        }
        this.setConnection('idle')
    }

    /**
     * Close the open run's stream once its reply is complete, without recording a cancellation.
     *
     * Only ever after `RUN_FINISHED` — this is the invariant, not an optimisation. Up to that event
     * a client disconnect cancels the turn server-side and the reply is lost; from it on
     * the server commits the turn regardless and a disconnect cancels nothing but the after-reply
     * work (follow-up suggestions) the next turn makes moot. So it refuses rather than aborts a run
     * that has not finished; `stop` is the path that cancels on purpose.
     *
     * Settles exactly like the stream closing on its own: everything buffered is folded first, then
     * the connection goes idle (and is published), so the post-turn bookkeeping keyed on that
     * transition (`ConversationController.keepTurns`) sees the finished turn before the next begins.
     */
    private closeFinishedRun(): void {
        if (!this.replyFinished || this.cancelRun === null) return
        const cancel = this.cancelRun
        this.cancelRun = null
        cancel()
        this.drainBuffer()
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
        this.replyFinished = false
        // Subscribers can stop the run synchronously on the very first notification.
        // Install its cancel handle before publishing, and ignore all callbacks after a stop.
        const controller = new AbortController()
        const { signal } = controller
        this.cancelRun = () => controller.abort()
        this.setConnection('streaming')
        if (signal.aborted) return
        runAgent(
            this.config.url,
            input,
            {
                onEvent: (event) => {
                    if (signal.aborted) return
                    // Legacy servers can omit these IDs. Keep this request's thread across
                    // turns and give the accepted turn its own run ID in the local log.
                    this.ingest(event.type === 'RUN_STARTED' ? {
                        ...event,
                        threadId: event.threadId ?? input.threadId,
                        runId: event.runId ?? input.runId,
                    } : event)
                },
                onError: (error) => {
                    if (signal.aborted) return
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
                    if (signal.aborted) return
                    this.cancelRun = null
                    // Publish the last batch and idle together. A subscriber may send the
                    // next message on that notification, and own the connection from then on.
                    this.drainBuffer()
                    this.setConnection('idle')
                },
            },
            { headers: this.config.headers, signal }
        )
    }

    private setConnection(connection: ConnectionState): void {
        // No run open means no phase: going idle clears it here rather than at each of the three
        // call sites that end a run (stop, the stream closing, dispose).
        const phase = connection === 'idle' ? 'idle' : this.phase
        const replyFinished = connection === 'idle' ? false : this.replyFinished
        if (this.connection === connection && this.phase === phase && this.replyFinished === replyFinished) return
        this.connection = connection
        this.phase = phase
        this.replyFinished = replyFinished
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
            replyFinished: this.replyFinished,
            refusedDraft: this.refusedDraft,
            answersQueued: this.queuedAnswers.length > 0,
        }
    }
}
