import { StrictMode, useEffect } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import { registerChatPlugin, type ChatPlugin, type ChatPluginUiContext } from '../src/plugins'

/**
 * Focus the window until `assertion` holds. The gate attaches its focus listener in an effect that
 * can run after the children are on screen, so a single focus right after they appear can be missed.
 */
async function refocusUntil(assertion: () => void) {
    await waitFor(() => {
        fireEvent.focus(window)
        assertion()
    })
}

Element.prototype.scrollTo = () => {}

function deferred<T>() {
    let resolve!: (value: T) => void
    const promise = new Promise<T>((yes) => { resolve = yes })
    return { promise, resolve }
}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'content-type': 'application/json' },
})
const replay = (content: string, permission = 'read') => ({
    turns: [{ user: { message_id: content, content }, events: [] }],
    owned: false, permission,
})

function observePlugin() {
    let current: ChatPluginUiContext
    const plugin: ChatPlugin = {
        name: 'observe',
        Ui: ({ ctx }) => { current = ctx; return null },
    }
    return { plugins: [plugin], context: () => current }
}

/** A mounted widget with one turn in flight and the run's fetch still open — the state every
 *  "what happens to a running reply when…" case starts from. */
async function widgetWithRunInFlight() {
    let runSignal: AbortSignal
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/config')) return json({})
        runSignal = init!.signal!
        return new Promise<Response>((_, reject) => {
            runSignal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
        })
    }))
    const observer = observePlugin()
    const { unmount } = render(<ChatWidget url="/agui" variant="embedded" plugins={observer.plugins} />)
    await screen.findByLabelText('Message the agent')
    const store = observer.context().store
    act(() => store.sendMessage('in flight'))
    await waitFor(() => expect(runSignal!).toBeDefined())
    return { store, observer, unmount, signal: () => runSignal }
}

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', '/')
})

describe('widget controller lifecycle', () => {
    it('opens shares with a usable controller under StrictMode and disposes on unmount', async () => {
        vi.stubGlobal('fetch', vi.fn(async (url: string) => {
            if (url.endsWith('/api/config')) return json({})
            if (url.includes('/api/share-links/')) return json({ conversation_id: 'shared' })
            return json(replay('strict replay'))
        }))
        const observer = observePlugin()
        const { unmount } = render(<StrictMode>
            <ChatWidget url="/agui" variant="embedded" shareToken="link" plugins={observer.plugins} />
        </StrictMode>)
        await screen.findByText('strict replay')
        expect(observer.context()).toMatchObject({ readOnly: true, sharedWithMe: true })
        const dispose = vi.spyOn(observer.context().store, 'dispose')
        unmount()
        expect(dispose).toHaveBeenCalledTimes(1)
    })

    it('token changes abort old replay reads and prevent old content or expiry reaching the new principal', async () => {
        const old = deferred<Response>()
        let oldSignal: AbortSignal
        const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
            if (url.endsWith('/api/config')) return json({})
            if (url.includes('/api/share-links/')) return json({ conversation_id: 'shared' })
            const token = (init?.headers as Record<string, string>).Authorization
            if (token === 'Bearer old') {
                oldSignal = init!.signal!
                return old.promise
            }
            return json(replay('new principal', 'write'))
        })
        vi.stubGlobal('fetch', fetchMock)
        const observer = observePlugin()
        const onAuthError = vi.fn()
        const props = { url: '/agui', variant: 'embedded' as const, shareToken: 'link',
            plugins: observer.plugins, onAuthError }
        const { rerender } = render(<ChatWidget {...props} token="old" />)
        await waitFor(() => expect(oldSignal!).toBeDefined())
        const oldContext = observer.context()
        rerender(<ChatWidget {...props} token="new" />)
        await screen.findByText('new principal')
        expect(oldSignal!.aborted).toBe(true)
        expect(observer.context()).toMatchObject({
            readOnly: false, sharedWithMe: true, authHeaders: { Authorization: 'Bearer new' },
        })
        await act(async () => {
            old.resolve(json({ detail: 'old credential expired' }, 401))
            oldContext.onAuthError()
        })
        expect(onAuthError).not.toHaveBeenCalled()
        expect(screen.queryByRole('alert')).not.toBeInTheDocument()
        expect(screen.getByText('new principal')).toBeInTheDocument()
    })

    it('a fresh token clears expiry and reopens the same share with a fresh once-only signal', async () => {
        vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
            if (url.endsWith('/api/config')) return json({})
            const token = (init?.headers as Record<string, string>).Authorization
            if (token === 'Bearer expired') return json({ detail: 'expired' }, 401)
            if (url.includes('/api/share-links/')) return json({ conversation_id: 'shared' })
            return json(replay('renewed'))
        }))
        const observer = observePlugin()
        const first = vi.fn()
        const latest = vi.fn()
        const props = { url: '/agui', variant: 'embedded' as const, shareToken: 'link',
            plugins: observer.plugins }
        const { rerender } = render(<ChatWidget {...props} token="expired" onAuthError={first} />)
        await screen.findByText(/session has expired/i)
        expect(first).toHaveBeenCalledTimes(1)
        rerender(<ChatWidget {...props} token="fresh" onAuthError={first} />)
        await screen.findByText('renewed')
        expect(screen.queryByText(/session has expired/i)).not.toBeInTheDocument()
        const store = observer.context().store
        rerender(<ChatWidget {...props} token="fresh" onAuthError={latest} />)
        expect(observer.context().store).toBe(store)
        act(() => { observer.context().onAuthError(); observer.context().onAuthError() })
        expect(latest).toHaveBeenCalledTimes(1)
        expect(first).toHaveBeenCalledTimes(1)
    })

    /** The widget is going away, so nothing will ever read the reply — the abort is the point. */
    it('unmount aborts a live run', async () => {
        const { store, signal, unmount } = await widgetWithRunInFlight()
        unmount()
        expect(signal().aborted).toBe(true)
        expect(store.getState().connection).toBe('idle')
    })

    /**
     * The turn survives being navigated away from. Aborting here would reach the server as the
     * writer's stop and truncate a reply they only clicked away from, so New chat must
     * leave the fetch running even though its conversation is no longer on screen.
     */
    it('New chat leaves the running turn alone and reports it as still live', async () => {
        const { store, signal, observer } = await widgetWithRunInFlight()
        fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
        expect(signal().aborted).toBe(false)
        expect(store.getState().connection).toBe('streaming')
        expect(observer.context().store).not.toBe(store)
        expect(screen.queryByText('in flight')).not.toBeInTheDocument()
    })

    it('unmount aborts share resolution and prevents it from starting a replay', async () => {
        const resolve = deferred<Response>()
        let signal: AbortSignal
        const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
            if (url.endsWith('/api/config')) return json({})
            signal = init!.signal!
            return resolve.promise
        })
        vi.stubGlobal('fetch', fetchMock)
        const { unmount } = render(<ChatWidget url="/agui" variant="embedded" shareToken="link" />)
        await waitFor(() => expect(signal!).toBeDefined())
        unmount()
        expect(signal!.aborted).toBe(true)
        await act(async () => { resolve.resolve(json({ conversation_id: 'late' })) })
        expect(fetchMock.mock.calls.some(([url]) => url.includes('/replay'))).toBe(false)
    })

    it('retains the full widget URL on a pre-login 401 without an expiry banner', async () => {
        window.history.replaceState({}, '', '/?share=link&keep=1#anchor')
        const fetchMock = vi.fn(async (url: string) => url.endsWith('/api/config')
            ? json({}) : json({ detail: 'Sign in first' }, 401))
        vi.stubGlobal('fetch', fetchMock)
        const onAuthError = vi.fn()
        render(<ChatWidget url="/agui" onAuthError={onAuthError} />)
        await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => url.includes('/api/share-links/'))).toBe(true))
        await act(async () => {})
        expect(window.location.search).toBe('?share=link&keep=1')
        expect(window.location.hash).toBe('#anchor')
        expect(screen.queryByRole('alert')).not.toBeInTheDocument()
        expect(onAuthError).not.toHaveBeenCalled()
    })
})

describe('server-enabled plugins', () => {
    it.each([
        ['full', false],
        ['embedded', false],
        ['full', true],
        ['embedded', true],
    ] as const)('installs the fold before a plugin starts its first turn (%s, StrictMode=%s)',
        async (variant, strict) => {
            const plugin: ChatPlugin = {
                name: 'autostart',
                events: () => ({
                    name: 'autostart.suggestion',
                    reduce: (conversation) => ({
                        ...conversation,
                        followups: ['Suggested by the plugin'],
                    }),
                }),
                Ui: ({ ctx }) => {
                    useEffect(() => {
                        if (!ctx.openedConversation && ctx.store.getState().log.length === 0) {
                            ctx.store.sendMessage('Start my conversation')
                        }
                    }, [ctx.store, ctx.openedConversation])
                    return null
                },
            }
            registerChatPlugin(plugin)

            const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
                if (url.endsWith('/api/config')) return json({ ui: { plugins: [plugin.name] } })
                if (url === '/agui') {
                    const { threadId, runId } = JSON.parse(String(init.body))
                    const events = [
                        { type: 'RUN_STARTED', threadId, runId },
                        { type: 'TEXT_MESSAGE_START', messageId: 'reply', role: 'assistant' },
                        { type: 'TEXT_MESSAGE_CONTENT', messageId: 'reply', delta: 'Agent reply' },
                        { type: 'TEXT_MESSAGE_END', messageId: 'reply' },
                        { type: 'CUSTOM', name: 'autostart.suggestion', value: {} },
                        { type: 'RUN_FINISHED', threadId, runId },
                    ]
                    return new Response(
                        events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''),
                        { headers: { 'content-type': 'text/event-stream' } }
                    )
                }
                throw new Error(`Unexpected request: ${url}`)
            })
            vi.stubGlobal('fetch', fetchMock)
            const widget = <ChatWidget url="/agui" variant={variant} />
            render(strict ? <StrictMode>{widget}</StrictMode> : widget)

            await screen.findByText('Agent reply')
            expect(fetchMock.mock.calls.filter(([url]) => url === '/agui')).toHaveLength(1)
            expect(await screen.findByRole('button', {
                name: 'Suggested by the plugin',
            })).toBeInTheDocument()
        })
})

it('supplies host metadata to the actual widget store without resetting it on a callback update', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({})))
    const observer = observePlugin()
    const first = vi.fn(() => { throw new Error('first metadata') })
    const next = vi.fn(() => { throw new Error('next metadata') })
    const { rerender } = render(<ChatWidget url="/agui" plugins={observer.plugins} getForwardedProps={first} />)
    await waitFor(() => expect(observer.context()).toBeDefined())
    const store = observer.context().store
    expect(() => store.sendMessage('hello')).toThrow('first metadata')
    rerender(<ChatWidget url="/agui" plugins={observer.plugins} getForwardedProps={next} />)
    expect(observer.context().store).toBe(store)
    expect(() => store.respondToConfirmation('confirmation', true)).toThrow('next metadata')
})

it('gates plugin effects and clears the old conversation when a cookie identifies another user', async () => {
    const initial = deferred<Response>()
    let user = 'alice'
    let first = true
    const mounted = vi.fn()
    const removed = vi.fn()
    let current: ChatPluginUiContext
    const plugin: ChatPlugin = { name: 'private-probe', Ui: ({ ctx }) => {
        current = ctx
        useEffect(() => { mounted(); return removed }, [])
        return <span data-testid="private-plugin">Private plugin</span>
    } }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json({ authentication: { enabled: true, providers: [{ name: 'password', display_name: 'password', kind: 'credentials' }] } })
        if (url.endsWith('/api/auth/user')) {
            if (first) { first = false; return initial.promise }
            return user ? json({ user_id: user }) : json({}, 401)
        }
        return json({ conversations: [] })
    }))
    render(<ChatWidget url="/agui" plugins={[plugin]} />)
    await waitFor(() => expect(first).toBe(false))
    expect(mounted).not.toHaveBeenCalled()
    await act(async () => initial.resolve(json({ user_id: 'alice' })))
    await screen.findByTestId('private-plugin')
    const old = current!.store
    act(() => old.append([{ type: 'USER_MESSAGE', id: 'secret', content: 'Alice private draft' }]))
    await screen.findByText('Alice private draft')
    user = 'bob'
    await refocusUntil(() => expect(current!.store).not.toBe(old))
    expect(current!.store.getState().log).toEqual([])
    expect(screen.queryByText('Alice private draft')).not.toBeInTheDocument()
    expect(removed).toHaveBeenCalledOnce()
    expect(mounted).toHaveBeenCalledTimes(2)
    user = ''
    await refocusUntil(() => expect(screen.queryByTestId('private-plugin')).not.toBeInTheDocument())
    expect(removed).toHaveBeenCalledTimes(2)
})
