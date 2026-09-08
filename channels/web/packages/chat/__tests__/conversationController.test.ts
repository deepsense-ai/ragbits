import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore, HistoryApiError, type ConversationReplay, type HistoryClient, type Conversation } from '@ragbits/agui'
import { ConversationController, type ConversationState } from '../src/conversationController'
import type { ChatPlugin } from '../src/plugins'

function deferred<T>() {
    let resolve!: (value: T) => void
    let reject!: (error: unknown) => void
    const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
    return { promise, resolve, reject }
}

function replay(id: string, owned = true, permission: 'read' | 'write' = 'write'): ConversationReplay {
    return {
        entries: [
            { type: 'RUN_STARTED', threadId: id, runId: `run-${id}` },
            { type: 'USER_MESSAGE', id: `message-${id}`, content: id },
            { type: 'RUN_FINISHED', threadId: id, runId: `run-${id}` },
        ],
        owned, permission, feedback: new Map(),
    }
}

const controllers: ConversationController[] = []
function setup(shareAuth: 'sign-in' | 'expire' = 'expire') {
    const history = {
        load: vi.fn<HistoryClient['load']>().mockImplementation(async (id) => replay(id)),
        resolveShareLink: vi.fn<HistoryClient['resolveShareLink']>()
            .mockImplementation(async (token) => ({ conversationId: token })),
    }
    const onAuthError = vi.fn()
    const controller = new ConversationController({
        url: '/agui', history, onAuthError, shareAuth, plugins: [],
    })
    controllers.push(controller)
    return { controller, history, onAuthError }
}

afterEach(() => {
    controllers.splice(0).forEach((controller) => controller.dispose())
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

describe('conversation navigation', () => {
    it.each([
        [true, 'write', false, false],
        [false, 'write', false, true],
        [false, 'read', true, true],
    ] as const)('publishes folded replay and access together (owned=%s, permission=%s)',
        async (owned, permission, readOnly, sharedWithMe) => {
            const { controller, history } = setup()
            const previous = controller.getState().store
            const dispose = vi.spyOn(previous, 'dispose')
            const loaded = replay('shared', owned, permission)
            history.load.mockResolvedValue(loaded)
            const snapshots: ConversationState[] = []
            controller.subscribe(() => snapshots.push(controller.getState()))

            expect(await controller.open('shared')).toBe(true)
            const state = controller.getState()
            expect(state).toMatchObject({ readOnly, sharedWithMe, loading: false })
            expect(state.openedConversation).toEqual({ id: 'shared', replay: loaded })
            expect(state.store.getState().conversation.threadId).toBe('shared')
            expect(dispose).toHaveBeenCalledTimes(1)
            expect(snapshots.filter((snapshot) => snapshot.store !== previous)).toEqual([state])

            const opened = state.openedConversation
            expect(await controller.reload('shared')).toBe(true)
            expect(controller.getState().openedConversation).not.toBe(opened)
            controller.newConversation()
            expect(controller.getState()).toMatchObject({
                readOnly: false, sharedWithMe: false, openedConversation: null, loading: false,
            })
            expect(controller.getState().store.getState().log).toEqual([])
        })

    it('keeps the current conversation and permissions on a failed reload', async () => {
        const { controller, history } = setup()
        history.load.mockResolvedValueOnce(replay('shared', false, 'read'))
        await controller.open('shared')
        const before = controller.getState()
        history.load.mockRejectedValueOnce(new HistoryApiError(404, 'Conversation erased'))
        expect(await controller.reload('shared')).toBe(false)
        expect(controller.getState()).toEqual({ ...before, shareNotice: 'Conversation erased' })
        controller.dismissNotice()
        expect(controller.getState()).toEqual(before)
    })

    it('aborts an older open and ignores its late success', async () => {
        const { controller, history } = setup()
        const first = deferred<ConversationReplay>()
        history.load.mockReturnValueOnce(first.promise)
        const opening = controller.open('first')
        const signal = history.load.mock.calls[0][1]!
        await controller.open('second')
        const latest = controller.getState()
        expect(signal.aborted).toBe(true)
        first.resolve(replay('first', false, 'read'))
        expect(await opening).toBe(false)
        expect(controller.getState()).toBe(latest)
    })

    it.each([new Error('network failed'), new HistoryApiError(401, 'expired')])(
        'ignores errors from a superseded load: %s', async (error) => {
            const { controller, history, onAuthError } = setup()
            const first = deferred<ConversationReplay>()
            history.load.mockReturnValueOnce(first.promise)
            const opening = controller.open('first')
            await controller.open('second')
            const latest = controller.getState()
            first.reject(error)
            expect(await opening).toBe(false)
            expect(controller.getState()).toBe(latest)
            expect(onAuthError).not.toHaveBeenCalled()
        })

    it('New supersedes both share resolution and replay loading', async () => {
        const { controller, history } = setup()
        const resolve = deferred<{ conversationId: string }>()
        history.resolveShareLink.mockReturnValueOnce(resolve.promise)
        const sharing = controller.openShare('link')
        const resolveSignal = history.resolveShareLink.mock.calls[0][1]!
        controller.newConversation()
        resolve.resolve({ conversationId: 'shared' })
        expect(await sharing).toBe('superseded')
        expect(resolveSignal.aborted).toBe(true)
        expect(history.load).not.toHaveBeenCalled()

        const load = deferred<ConversationReplay>()
        history.load.mockReturnValueOnce(load.promise)
        const opening = controller.open('old')
        controller.newConversation()
        const fresh = controller.getState()
        load.resolve(replay('old'))
        expect(await opening).toBe(false)
        expect(controller.getState()).toBe(fresh)
    })

    it('a share open is one operation through resolution and replay', async () => {
        const { controller, history } = setup()
        const load = deferred<ConversationReplay>()
        history.load.mockReturnValueOnce(load.promise)
        const sharing = controller.openShare('link')
        await vi.waitFor(() => expect(history.load).toHaveBeenCalledTimes(1))
        expect(history.load.mock.calls[0][1]).toBe(history.resolveShareLink.mock.calls[0][1])
        await controller.open('selected')
        const selected = controller.getState()
        load.resolve(replay('link', false, 'read'))
        expect(await sharing).toBe('superseded')
        expect(controller.getState()).toBe(selected)
    })

    it('disposal aborts pending reads, releases the store once, and fences late work', async () => {
        const { controller, history, onAuthError } = setup()
        const load = deferred<ConversationReplay>()
        history.load.mockReturnValueOnce(load.promise)
        const opening = controller.open('pending')
        const state = controller.getState()
        const dispose = vi.spyOn(state.store, 'dispose')
        const listener = vi.fn()
        controller.subscribe(listener)
        controller.dispose()
        controller.dispose()
        expect(history.load.mock.calls[0][1]!.aborted).toBe(true)
        load.reject(new HistoryApiError(401, 'expired'))
        expect(await opening).toBe(false)
        controller.authError()
        controller.newConversation()
        expect(await controller.open('ignored')).toBe(false)
        expect(dispose).toHaveBeenCalledTimes(1)
        expect(listener).not.toHaveBeenCalled()
        expect(onAuthError).not.toHaveBeenCalled()
        expect(controller.getState()).toBe(state)
    })
})

describe('credential rejection', () => {
    it.each(['load', 'resolveShareLink'] as const)('embedded share %s routes 401 to one expiry signal', async (method) => {
        const { controller, history, onAuthError } = setup()
        history[method].mockRejectedValue(new HistoryApiError(401, 'Not authenticated'))
        expect(await controller.openShare('link')).toBe('unauthenticated')
        controller.authError()
        expect(await controller.openShare('another')).toBe('unauthenticated')
        expect(controller.getState()).toMatchObject({ authExpired: true, loading: false, shareNotice: null })
        expect(onAuthError).toHaveBeenCalledTimes(1)
    })

    it.each(['load', 'resolveShareLink'] as const)('full share %s preserves the sign-in path without expiring', async (method) => {
        const { controller, history, onAuthError } = setup('sign-in')
        history[method].mockRejectedValue(new HistoryApiError(401, 'Sign in'))
        expect(await controller.openShare('link')).toBe('unauthenticated')
        expect(controller.getState()).toMatchObject({ authExpired: false, loading: false, shareNotice: null })
        expect(onAuthError).not.toHaveBeenCalled()
    })

    it('routes a run rejection through the same expiry transition and retains the recorded error', async () => {
        const { controller, onAuthError } = setup()
        vi.stubGlobal('fetch', vi.fn(async () => new Response(
            JSON.stringify({ detail: 'expired' }), { status: 401 }
        )))
        const store = controller.getState().store
        store.sendMessage('hello')
        await vi.waitFor(() => expect(onAuthError).toHaveBeenCalledTimes(1))
        expect(controller.getState()).toMatchObject({ store, authExpired: true, loading: false })
        expect(store.getState().log.at(-1)).toMatchObject({ type: 'RUN_ERROR', message: 'expired' })
        controller.authError()
        expect(onAuthError).toHaveBeenCalledTimes(1)
    })

    it('ordinary full-widget navigation still signals expiry', async () => {
        const { controller, history, onAuthError } = setup('sign-in')
        history.load.mockRejectedValue(new HistoryApiError(401, 'Sign in'))
        expect(await controller.open('conversation')).toBe(false)
        expect(onAuthError).toHaveBeenCalledTimes(1)
    })

    it('a web-surface rejection supersedes a pending replay', async () => {
        const { controller, history, onAuthError } = setup()
        const load = deferred<ConversationReplay>()
        history.load.mockReturnValueOnce(load.promise)
        const opening = controller.open('pending')
        controller.authError()
        expect(history.load.mock.calls[0][1]!.aborted).toBe(true)
        load.resolve(replay('pending'))
        expect(await opening).toBe(false)
        expect(controller.getState().openedConversation).toBeNull()
        expect(onAuthError).toHaveBeenCalledTimes(1)
    })
})

describe('store lifecycle and fold configuration', () => {
    it('updates an unused store, but retains an opened empty replay and its permissions', async () => {
        const { controller, history } = setup()
        const initial = controller.getState().store
        const dispose = vi.spyOn(initial, 'dispose')
        const plugin: ChatPlugin = { name: 'host', events: vi.fn(() => ({ reduce: (conversation: Conversation) => conversation })) }
        controller.setPlugins([plugin])
        expect(dispose).toHaveBeenCalledTimes(1)
        expect(plugin.events).toHaveBeenCalledTimes(1)
        history.load.mockResolvedValue({ ...replay('empty', false, 'read'), entries: [] })
        await controller.open('empty')
        const opened = controller.getState()
        controller.setPlugins([])
        expect(controller.getState()).toBe(opened)
        controller.newConversation()
        expect(controller.getState().readOnly).toBe(false)
    })

    it('a throwing fold keeps the old conversation and disposes the candidate store', async () => {
        const { controller } = setup()
        await controller.open('previous')
        const previous = controller.getState()
        const dispose = vi.spyOn(ChatStore.prototype, 'dispose')
        const folding = vi.spyOn(ChatStore.prototype, 'loadLog').mockImplementationOnce(() => {
            throw new Error('bad fold')
        })
        expect(await controller.open('broken')).toBe(false)
        expect(controller.getState()).toEqual({ ...previous, shareNotice: 'bad fold' })
        expect(folding).toHaveBeenCalledTimes(1)
        expect(dispose).toHaveBeenCalledTimes(1)
        expect(dispose.mock.instances[0]).not.toBe(previous.store)
    })
})
