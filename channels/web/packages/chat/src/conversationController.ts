import { ChatStore, HistoryApiError, type HistoryClient, type LogEntry } from '@ragbits/agui'
import { eventPluginsOf, type ChatPlugin, type NewConversationOptions, type OpenedConversation } from './plugins'
import {
    firstMessageTitle,
    LocalTranscripts,
    liveTurn,
    mergeReplay,
    type KeptTitleSource,
    type TranscriptStorage,
} from './localTranscripts'

export interface ConversationState {
    readonly store: ChatStore
    readonly openedConversation: OpenedConversation | null
    readonly readOnly: boolean
    readonly sharedWithMe: boolean
    readonly shareNotice: string | null
    readonly authExpired: boolean
    readonly loading: boolean
    /** Conversations answering off-screen right now, so the UI can say which ones are still
     *  working. Never includes the conversation on screen — read its store for that. */
    readonly liveConversationIds: readonly string[]
}

type OpenResult = 'opened' | 'failed' | 'unauthenticated' | 'superseded'

/** Which conversation is on screen and how the writer may act on it — everything a navigation
 *  away has to keep if that conversation is to come back exactly as it was left. */
type ConversationSlice = Pick<
    ConversationState,
    'store' | 'openedConversation' | 'readOnly' | 'sharedWithMe'
>

/** A conversation left behind with its run still open (see {@link ConversationController.retain}). */
interface LiveConversation extends ConversationSlice {
    /** Stop watching for the run to end — called when the entry leaves the registry, by either door. */
    readonly unwatch: () => void
}

const NO_LIVE_CONVERSATIONS: readonly string[] = []
const NO_KEPT_TURNS: ReadonlyMap<string, readonly LogEntry[]> = new Map()
const NO_KEPT_TITLES: ReadonlyMap<string, string> = new Map()

interface ControllerConfig {
    url: string
    headers?: Record<string, string>
    getForwardedProps?: (run: { resume: boolean }) => Record<string, unknown>
    history: Pick<HistoryClient, 'load' | 'resolveShareLink'>
    plugins: ChatPlugin[]
    /** Only the full widget can preserve a share link across a sign-in redirect. */
    shareAuth: 'sign-in' | 'expire'
    onAuthError?: () => void
    /** Where this browser keeps its own turns; absent — the default — keeps none. Used
     *  only once {@link ConversationController.setTranscriptUser} names whose they are. */
    transcripts?: TranscriptStorage | null
}

/**
 * One mounted widget's conversation navigation. The store, replay metadata and access flags
 * change in one publication, after the replay has folded successfully. Failed opens retain the
 * current conversation; superseded opens cannot publish either content or errors.
 *
 * Navigating away does not end the turn it navigates away from. A conversation whose run is
 * still open is **retained** rather than disposed, keeps streaming into its own log, and is
 * handed straight back — live, mid-reply — if the writer returns to it. That is what lets
 * several conversations answer at once, and it is a correctness property before it is a
 * convenience: see {@link ConversationController.retain}.
 *
 * Credentials and endpoints are fixed for its lifetime. The React adapter creates a new owner
 * when either changes, and disposes this one (including reads and every live run) on cleanup.
 * Conversation content remains exclusively the ChatStore's pure fold of the event log.
 */
export class ConversationController implements KeptTitleSource {
    private state: ConversationState
    private readonly listeners = new Set<() => void>()
    private pending: AbortController | null = null
    private disposed = false
    private plugins: ChatPlugin[]

    /** Conversations retained mid-run, in the order they were left. Small by construction: one
     *  entry per turn the writer started and walked away from, each gone as soon as it answers. */
    private live: LiveConversation[] = []
    /** `live`'s ids, recomputed only when they change, so a published snapshot that says nothing
     *  new about them keeps the same array — 20 store notifications a second per live run would
     *  otherwise re-render every consumer that reads it. */
    private liveIds: readonly string[] = NO_LIVE_CONVERSATIONS
    /** The signed-in user's kept turns, or null when there is no storage or nobody to keep them for. */
    private local: LocalTranscripts | null = null

    constructor(private readonly config: ControllerConfig) {
        this.plugins = config.plugins
        this.state = {
            store: this.makeStore(),
            openedConversation: null,
            readOnly: false,
            sharedWithMe: false,
            shareNotice: null,
            authExpired: false,
            loading: false,
            liveConversationIds: NO_LIVE_CONVERSATIONS,
        }
    }

    getState = (): ConversationState => this.state

    subscribe = (listener: () => void): (() => void) => {
        this.listeners.add(listener)
        return () => this.listeners.delete(listener)
    }

    /** Config may arrive after the first render. Never discard a live or replayed conversation. */
    setPlugins(plugins: ChatPlugin[]): void {
        if (this.disposed || (
            plugins.length === this.plugins.length &&
            plugins.every((plugin, index) => plugin === this.plugins[index])
        )) return
        this.plugins = plugins
        const current = this.state.store.getState()
        if (
            !this.state.openedConversation &&
            current.log.length === 0 &&
            current.connection === 'idle'
        ) {
            this.replace(this.makeStore(), null)
        }
    }

    /**
     * Whose turns this browser keeps, from the sign-in gate's verified answer — null once nobody is
     * signed in. Everything kept for anyone else is deleted, so a change of account or
     * a sign-out leaves nothing of the previous user's transcripts behind. A no-op without storage.
     *
     * A user can be named after a conversation was opened without one — an embedded widget opens
     * its host's conversation before the server's config says sign-in is off. That conversation is
     * folded again, once, with this user's copy (see {@link refresh} for when that is skipped).
     */
    setTranscriptUser = (user: string | null): void => {
        const storage = this.config.transcripts
        if (this.disposed || !storage) return
        if (user !== null && this.local?.user === user) return
        const named = this.local === null && user !== null
        this.local = user === null ? null : new LocalTranscripts(storage, user)
        void LocalTranscripts.retainOnly(storage, user)
        const id = this.state.openedConversation?.id
        if (named && id !== undefined) void this.refresh(id)
    }

    /** A conversation was deleted: drop this browser's copy of it too. */
    forgetTranscript = (id: string): void => {
        this.local?.forget(id)
    }

    /** The titles this browser kept for the current user, by conversation id; empty when it keeps
     *  none. Never rejects. */
    keptTitles = (): Promise<ReadonlyMap<string, string>> =>
        this.local?.titles() ?? Promise.resolve(NO_KEPT_TITLES)

    /** The writer renamed a conversation here: keep the name as typed, so this browser does not
     *  show the server's rewrite of it. False when nothing is kept. */
    keepTitle = (id: string, title: string): boolean => {
        const local = this.local
        if (local === null) return false
        local.saveTitle(id, title)
        return true
    }

    /** Called by the sign-in gate when the verified cookie session changes or is lost. */
    resetSession = (): void => {
        if (this.disposed) return
        // Before the stores go: a run the change of session cancels must not be kept for whoever
        // was signed in. The gate names the new user right after this.
        this.local = null
        this.state = { ...this.state, authExpired: false, shareNotice: null }
        // Not retained: a retained run continues on the credentials it was started with, and those
        // are exactly what just changed. Whoever is signed in now must not inherit a stream — nor
        // the transcript it is still writing into — from whoever was signed in before.
        this.discardLive()
        // Stop the visible run before navigation can retain it or the next user is named.
        this.state.store.stop()
        this.newConversation()
    }

    /**
     * Leave for a fresh conversation. With `parentConversationId` the fresh one is started from that
     * conversation: every run of its store forwards the id, and the server keeps it on
     * the turn that creates the conversation and ignores it after. Checked at runtime as well as by
     * type, because a button's `onClick` hands its event to whatever it is given.
     */
    newConversation = (options?: NewConversationOptions): void => {
        if (this.disposed) return
        this.cancelPending()
        const parent = options?.parentConversationId
        this.replace(this.makeStore(typeof parent === 'string' && parent !== '' ? parent : null), null)
    }

    open = async (id: string): Promise<boolean> =>
        (await this.navigate(id, false, 'This conversation could not be opened.')) === 'opened'

    reload = async (id: string): Promise<boolean> =>
        (await this.navigate(id, false, 'This conversation could not be reloaded.')) === 'opened'

    /**
     * Fold the server's log of the conversation on screen into the store already showing it, so a
     * turn written elsewhere appears without replacing the view: the reader keeps their scroll
     * position and the composer keeps its draft. Does nothing while a turn is in flight here, and
     * drops the replay if anything happened on screen while it was loading — it would be older
     * than what the reader is looking at.
     */
    refresh = async (id: string): Promise<boolean> => {
        const { store } = this.onScreen()
        const quiet = () => {
            const s = store.getState()
            return (
                s.connection !== 'streaming' &&
                s.phase !== 'finishing' &&
                // A replay would drop answers held for the run's other cards.
                !s.answersQueued &&
                (s.refusedDraft === null || s.refusedDraft.taken)
            )
        }
        if (this.disposed || this.pending !== null || ConversationController.idOf(this.onScreen()) !== id || !quiet())
            return false
        const before = store.getState().conversation
        try {
            const [replay, kept] = await Promise.all([this.config.history.load(id), this.keptTurns(id)])
            if (this.disposed || this.onScreen().store !== store || store.getState().conversation !== before)
                return false
            store.loadLog(mergeReplay(replay, kept))
            // A shared conversation can change permissions between reads. Keep this
            // store and the writer's draft, but update the composer and owner controls.
            const accessChanged = this.state.readOnly !== (replay.permission !== 'write') ||
                this.state.sharedWithMe !== !replay.owned
            if (accessChanged && !this.disposed && this.state.store === store) {
                this.replace(store, { id, replay })
            }
            return true
        } catch {
            return false
        }
    }

    openShare = (token: string): Promise<OpenResult> =>
        this.navigate(token, true, 'This share link could not be opened.')

    dismissNotice = (): void => {
        if (!this.disposed) this.publish({ ...this.state, shareNotice: null })
    }

    /** Also used by web surfaces. One signal per credential lifetime, regardless of the source. */
    authError = (): void => {
        if (this.disposed) return
        const signalHost = !this.state.authExpired
        this.cancelPending()
        this.publish({ ...this.state, authExpired: true, loading: false })
        if (signalHost) this.config.onAuthError?.()
    }

    dispose(): void {
        if (this.disposed) return
        this.disposed = true
        this.local = null
        this.cancelPending()
        this.discardLive()
        this.state.store.dispose()
        this.listeners.clear()
        this.config.transcripts?.close()
    }

    private makeStore(parentConversationId: string | null = null): ChatStore {
        const base = this.config.getForwardedProps
        const store = new ChatStore({
            url: this.config.url,
            headers: this.config.headers,
            getForwardedProps:
                parentConversationId === null
                    ? base
                    : (run) => ({ ...(base?.(run) ?? {}), parent_conversation_id: parentConversationId }),
            plugins: eventPluginsOf(this.plugins),
            // A late 401 from a replaced store cannot expire its successor.
            onAuthError: () => {
                if (this.state.store === store) this.authError()
            },
        })
        if (this.config.transcripts) this.keepTurns(store)
        return store
    }

    /**
     * Keep each turn `store` streams once its run closes — finished, failed or stopped by the
     * writer alike, as far as it got: that is the prefix the server records for a cancelled turn,
     * and the merge substitutes only turns the server has. A run this controller ends
     * itself (a change of session, disposal) is not kept: `local` is cleared before it ends them.
     *
     * The conversation's title is kept as the server derives it on the first turn: the summary
     * that run streams, kept the moment it folds, else its first message. Only a run open here
     * counts, never a title a replay folds (the server's stored one), and never a later run's.
     */
    private keepTurns(store: ChatStore): void {
        let connection = store.getState().connection
        let title = store.getState().conversation.title
        let from: number | null = null
        // Whether the open run is the conversation's first turn, and whether it streamed a title.
        // The server titles a conversation once (`set_title_if_empty`), so only that run's title is
        // kept here: a later run's summary must not overwrite it, nor a rename made here.
        let opening = false
        let titled = false
        store.subscribe(() => {
            const state = store.getState()
            if (state.conversation.title !== title) {
                title = state.conversation.title
                const live = connection === 'streaming' || state.connection === 'streaming'
                const id = state.conversation.threadId
                if (live && opening && title !== null && id !== null) {
                    this.local?.saveTitle(id, title)
                    titled = true
                }
            }
            if (state.connection === connection) return
            connection = state.connection
            if (connection === 'streaming') {
                // `sendMessage`/`respondToConfirmation` append the turn's first entry, then open the run.
                from = state.log.length - 1
                opening = !state.log.slice(0, from).some((entry) => entry.type === 'RUN_STARTED')
                titled = false
                return
            }
            const start = from
            from = null
            const local = this.local
            const id = state.conversation.threadId
            if (start === null || local === null || id === null) return
            const turn = liveTurn(state.log, start)
            if (turn === null) return
            local.save(id, turn.runId, turn.entries)
            // An agent that streams no title leaves the server's own: the first message, cut to
            // `MAX_TITLE_LENGTH` (`rb2.core.runtime`), which a persistence policy may redact.
            const first = turn.entries[0]
            if (opening && !titled && first?.type === 'USER_MESSAGE') {
                const hint = firstMessageTitle(first.content)
                if (hint !== null) local.saveTitle(id, hint)
            }
        })
    }

    /** The turns this browser kept for `id`; empty when it keeps none. Never rejects. */
    private keptTurns(id: string): Promise<ReadonlyMap<string, readonly LogEntry[]>> {
        return this.local?.turns(id) ?? Promise.resolve(NO_KEPT_TURNS)
    }

    private cancelPending(): void {
        const pending = this.pending
        this.pending = null
        pending?.abort()
    }

    private async navigate(value: string, share: boolean, fallback: string): Promise<OpenResult> {
        if (this.disposed) return 'superseded'
        this.cancelPending()
        const request = new AbortController()
        this.pending = request
        this.publish({ ...this.state, loading: true, ...(share ? { shareNotice: null } : {}) })
        const current = () => !this.disposed && this.pending === request
        try {
            const id = share
                ? (await this.config.history.resolveShareLink(value, request.signal)).conversationId
                : value
            if (!current()) return 'superseded'
            const live = this.liveConversation(id)
            if (live !== null) {
                this.pending = null
                this.settle(live)
                return 'opened'
            }
            const visible = this.onScreen()
            const before = ConversationController.idOf(visible) === id ? visible.store.getState() : null
            const local = this.local
            const [replay, keptBefore] = await Promise.all([
                this.config.history.load(id, request.signal),
                this.keptTurns(id),
            ])
            // A user named while this was loading: read their copy, not the one read for nobody.
            const kept = current() && this.local !== local ? await this.keptTurns(id) : keptBefore
            if (!current()) return 'superseded'
            // A send may have started and even finished while this same conversation
            // was reloading. The replay predates it, so keep the visible store.
            if (before && this.state.store === visible.store && visible.store.getState() !== before) {
                this.pending = null
                this.publish({ ...this.state, loading: false })
                return 'opened'
            }
            const store = this.makeStore()
            try {
                store.loadLog(mergeReplay(replay, kept))
            } catch (error) {
                store.dispose()
                throw error
            }
            this.pending = null
            this.replace(store, { id, replay })
            return 'opened'
        } catch (error: unknown) {
            if (!current()) return 'superseded'
            this.pending = null
            if (error instanceof HistoryApiError && error.status === 401) {
                if (share && this.config.shareAuth === 'sign-in') {
                    this.publish({ ...this.state, loading: false })
                } else {
                    this.authError()
                }
                return 'unauthenticated'
            }
            this.publish({
                ...this.state,
                loading: false,
                shareNotice: error instanceof Error ? error.message : fallback,
            })
            return 'failed'
        }
    }

    private replace(store: ChatStore, openedConversation: OpenedConversation | null): void {
        this.settle({
            store,
            openedConversation,
            readOnly: openedConversation !== null && openedConversation.replay.permission !== 'write',
            sharedWithMe: openedConversation !== null && !openedConversation.replay.owned,
        })
    }

    /** The conversation on screen, as the same shape a retained one is kept in. */
    private onScreen(): ConversationSlice {
        const { store, openedConversation, readOnly, sharedWithMe } = this.state
        return { store, openedConversation, readOnly, sharedWithMe }
    }

    /**
     * The conversation `id` if it is answering right now — retained off-screen, or the one on
     * screen — taking it out of the registry if that is where it was.
     *
     * A live run *is* the conversation, more completely than the server can describe it: the turn
     * in flight is not in the journal yet (a turn is written once, at the end), so replaying here
     * would show the writer their own question with nothing under it. Worse, the second store
     * would leave the live one with no way back to it, still streaming into a log nobody can
     * reach. This is why reopening the conversation already on screen — from the history panel,
     * or a reload after a rename — has to be answered from the screen rather than the server.
     */
    private liveConversation(id: string): ConversationSlice | null {
        const retained = this.take((entry) => ConversationController.idOf(entry) === id)
        if (retained !== null) return retained
        const current = this.onScreen()
        const live =
            current.store.getState().connection === 'streaming' &&
            ConversationController.idOf(current) === id
        return live ? current : null
    }

    /** Put `next` on screen and let go of what it replaces — retained while its run is open,
     *  disposed once there is nothing left to lose. */
    private settle(next: ConversationSlice): void {
        const previous = this.onScreen()
        this.publish({ ...this.state, ...next, loading: this.pending !== null })
        // Re-opening the conversation already on screen hands back the very store that is on it;
        // there is nothing to release, and disposing it would abort the run this exists to protect.
        if (previous.store === next.store) return
        if (previous.store.getState().connection === 'streaming') this.retain(previous)
        else previous.store.dispose()
    }

    /**
     * Keep a conversation whose run is still open, instead of disposing it.
     *
     * `ChatStore.dispose` aborts the run's fetch, and the server reads that disconnect as the
     * writer's stop: it tears the agent down and records the turn `cancelled`, keeping
     * only the prefix already delivered. Disposing on navigation therefore did not merely stop
     * *watching* a reply — it destroyed it, unrecoverably, for a writer who had only clicked
     * another conversation. Retained stores stream on into their own log, so the turn is recorded
     * whole whether or not anyone comes back to watch it, and several conversations can answer at
     * once. Each entry leaves the registry the moment its run closes.
     */
    private retain(slice: ConversationSlice): void {
        const unwatch = slice.store.subscribe(() => {
            if (slice.store.getState().connection === 'idle') this.release(slice.store)
            else this.refreshLive()
        })
        this.live.push({ ...slice, unwatch })
        this.refreshLive()
    }

    /** The run closed on a conversation nobody is watching: nothing left to keep it for. */
    private release(store: ChatStore): void {
        if (this.take((entry) => entry.store === store) === null) return
        // Deferred: this runs inside the store's own notification loop, and `dispose` clears that
        // listener set while it is being iterated — anything else still subscribed (a React tree
        // one commit behind) would silently stop hearing from a store it is still rendering.
        queueMicrotask(() => store.dispose())
    }

    /** Take a retained conversation out of the registry, stop watching it, and republish the ids.
     *  Every door out of the registry is this one, so no caller can forget the bookkeeping. */
    private take(match: (entry: LiveConversation) => boolean): LiveConversation | null {
        const index = this.live.findIndex(match)
        if (index === -1) return null
        const [entry] = this.live.splice(index, 1)
        entry.unwatch()
        this.refreshLive()
        return entry
    }

    /** Drop every retained conversation outright, runs and all. For the two moments where letting
     *  them finish would be wrong: this widget going away, and a change of session. */
    private discardLive(): void {
        for (const entry of this.live.splice(0)) {
            entry.unwatch()
            entry.store.dispose()
        }
        this.liveIds = NO_LIVE_CONVERSATIONS
    }

    /** Publish the retained ids when — and only when — they have actually changed. A brand-new
     *  chat joins the registry before it has an id at all, and acquires one when its RUN_STARTED
     *  folds, so this is driven by the stores rather than computed once on retention. */
    private refreshLive(): void {
        const ids = this.live
            .map((entry) => ConversationController.idOf(entry))
            .filter((id): id is string => id !== null)
        const unchanged =
            ids.length === this.liveIds.length &&
            ids.every((id, index) => id === this.liveIds[index])
        if (unchanged) return
        this.liveIds = ids.length === 0 ? NO_LIVE_CONVERSATIONS : ids
        this.publish({ ...this.state })
    }

    /** Which conversation a store is showing: the id it was opened under, else the thread the run
     *  claimed. Read at the moment it is needed, never cached — a new chat has neither until its
     *  own RUN_STARTED folds. */
    private static idOf(entry: ConversationSlice): string | null {
        return entry.openedConversation?.id ?? entry.store.getState().conversation.threadId
    }

    private publish(state: ConversationState): void {
        this.state = { ...state, liveConversationIds: this.liveIds }
        for (const listener of this.listeners) listener()
    }
}
