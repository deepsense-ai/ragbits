import { ChatStore, HistoryApiError, type HistoryClient } from '@ragbits/agui'
import { eventPluginsOf, type ChatPlugin, type OpenedConversation } from './plugins'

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

interface ControllerConfig {
    url: string
    headers?: Record<string, string>
    getForwardedProps?: () => Record<string, unknown>
    history: Pick<HistoryClient, 'load' | 'resolveShareLink'>
    plugins: ChatPlugin[]
    /** Only the full widget can preserve a share link across a sign-in redirect. */
    shareAuth: 'sign-in' | 'expire'
    onAuthError?: () => void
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
export class ConversationController {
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

    /** Called by the sign-in gate when the verified cookie session changes or is lost. */
    resetSession = (): void => {
        if (this.disposed) return
        this.state = { ...this.state, authExpired: false, shareNotice: null }
        // Not retained: a retained run continues on the credentials it was started with, and those
        // are exactly what just changed. Whoever is signed in now must not inherit a stream — nor
        // the transcript it is still writing into — from whoever was signed in before.
        this.discardLive()
        this.newConversation()
    }

    newConversation = (): void => {
        if (this.disposed) return
        this.cancelPending()
        this.replace(this.makeStore(), null)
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
                (s.refusedDraft === null || s.refusedDraft.taken)
            )
        }
        if (this.disposed || this.pending !== null || ConversationController.idOf(this.onScreen()) !== id || !quiet())
            return false
        const before = store.getState().conversation
        try {
            const replay = await this.config.history.load(id)
            if (this.disposed || this.onScreen().store !== store || store.getState().conversation !== before)
                return false
            store.loadLog(replay.entries)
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
        this.cancelPending()
        this.discardLive()
        this.state.store.dispose()
        this.listeners.clear()
    }

    private makeStore(): ChatStore {
        const store = new ChatStore({
            url: this.config.url,
            headers: this.config.headers,
            getForwardedProps: this.config.getForwardedProps,
            plugins: eventPluginsOf(this.plugins),
            // A late 401 from a replaced store cannot expire its successor.
            onAuthError: () => {
                if (this.state.store === store) this.authError()
            },
        })
        return store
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
            const replay = await this.config.history.load(id, request.signal)
            if (!current()) return 'superseded'
            const store = this.makeStore()
            try {
                store.loadLog(replay.entries)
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
     * writer's stop (ADR 0013): it tears the agent down and records the turn `cancelled`, keeping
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
