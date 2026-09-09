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
}

type OpenResult = 'opened' | 'failed' | 'unauthenticated' | 'superseded'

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
 * Credentials and endpoints are fixed for its lifetime. The React adapter creates a new owner
 * when either changes, and disposes this one (including reads and the live run) on cleanup.
 * Conversation content remains exclusively the ChatStore's pure fold of the event log.
 */
export class ConversationController {
    private state: ConversationState
    private readonly listeners = new Set<() => void>()
    private pending: AbortController | null = null
    private disposed = false
    private plugins: ChatPlugin[]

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
        const previous = this.state.store
        this.publish({
            ...this.state,
            store,
            openedConversation,
            readOnly: openedConversation !== null && openedConversation.replay.permission !== 'write',
            sharedWithMe: openedConversation !== null && !openedConversation.replay.owned,
            loading: this.pending !== null,
        })
        previous.dispose()
    }

    private publish(state: ConversationState): void {
        this.state = state
        for (const listener of this.listeners) listener()
    }
}
