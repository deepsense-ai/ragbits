import { StrictMode } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPlugin, ChatPluginUiContext } from '../src/plugins'

Element.prototype.scrollTo = () => {}
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const replay = (id: string) => ({
    turns: [{ user: { message_id: id, content: `Conversation ${id}` }, events: [] }],
    owned: false, permission: 'read',
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState({}, '', '/') })

it('opens an initial route after authentication, preserves grants, and reports new chat without reloading', async () => {
    let authenticate!: (response: Response) => void
    const auth = new Promise<Response>((resolve) => { authenticate = resolve })
    const fetcher = vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json({ authentication: { enabled: true, providers: [{ name: 'password', display_name: 'password', kind: 'credentials' }] } })
        if (url.endsWith('/api/auth/user')) return (await auth).clone()
        return json(replay('shared'))
    })
    vi.stubGlobal('fetch', fetcher)
    let context: ChatPluginUiContext
    const plugin: ChatPlugin = { name: 'probe', Ui: ({ ctx }) => { context = ctx; return null } }
    const onChange = vi.fn()
    const props = { url: '/agui', plugins: [plugin], onConversationChange: onChange }
    const view = render(<StrictMode><ChatWidget {...props} conversationId="shared" /></StrictMode>)
    await waitFor(() => expect(fetcher.mock.calls.some(([url]) => url.endsWith('/api/auth/user'))).toBe(true))
    expect(fetcher.mock.calls.some(([url]) => url.includes('/api/conversations/'))).toBe(false)
    await act(async () => authenticate(json({ user_id: 'alice' })))
    await screen.findByText('Conversation shared')
    expect(context!).toMatchObject({ readOnly: true, sharedWithMe: true, openedConversation: { id: 'shared' } })
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('shared'))
    const count = fetcher.mock.calls.length
    view.rerender(<StrictMode><ChatWidget {...props} conversationId="shared" /></StrictMode>)
    expect(fetcher.mock.calls).toHaveLength(count)
    fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(null))
    expect(screen.queryByText('Conversation shared')).not.toBeInTheDocument()
})

it('root navigation cancels a pending link and a late result cannot restore it', async () => {
    let resolve!: (response: Response) => void
    let signal: AbortSignal
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/config')) return json({})
        signal = init!.signal!
        return new Promise<Response>((done) => { resolve = done })
    }))
    const onChange = vi.fn()
    const props = { url: '/agui', onConversationChange: onChange }
    const view = render(<ChatWidget {...props} conversationId="slow" />)
    await waitFor(() => expect(signal!).toBeDefined())
    view.rerender(<ChatWidget {...props} conversationId={null} />)
    expect(signal!.aborted).toBe(true)
    await act(async () => resolve(json(replay('slow'))))
    expect(screen.queryByText('Conversation slow')).not.toBeInTheDocument()
    expect(onChange).toHaveBeenLastCalledWith(null)
})

it('failed and superseded links never publish old content or rewrite the failed route', async () => {
    let resolve!: (response: Response) => void
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json({})
        if (url.includes('conversation_id=slow')) return new Promise<Response>((done) => { resolve = done })
        return json({ detail: 'Revoked conversation' }, 404)
    }))
    const onChange = vi.fn()
    const props = { url: '/agui', onConversationChange: onChange }
    const view = render(<ChatWidget {...props} conversationId="slow" />)
    await waitFor(() => expect(resolve).toBeDefined())
    view.rerender(<ChatWidget {...props} conversationId="revoked" />)
    await screen.findByText('Revoked conversation')
    await act(async () => resolve(json(replay('slow'))))
    expect(onChange).not.toHaveBeenCalled()
    expect(screen.queryByText('Conversation slow')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(null))
})

it('an initial root preserves share resolution and the router history state', async () => {
    window.history.replaceState({ idx: 3, key: 'router-key' }, '', '/?share=token&keep=1#anchor')
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json({})
        if (url.includes('/api/share-links/')) return json({ conversation_id: 'shared' })
        return json(replay('shared'))
    }))
    const onChange = vi.fn()
    render(<StrictMode><ChatWidget url="/agui" conversationId={null} onConversationChange={onChange} /></StrictMode>)
    await screen.findByText('Conversation shared')
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('shared'))
    expect(window.location.search).toBe('?keep=1')
    expect(window.history.state).toEqual({ idx: 3, key: 'router-key' })
})

it('reports a server-assigned thread and accepts the host route echo without replaying it', async () => {
    const fetcher = vi.fn(async () => json({}))
    vi.stubGlobal('fetch', fetcher)
    let context: ChatPluginUiContext
    const plugin: ChatPlugin = { name: 'probe', Ui: ({ ctx }) => { context = ctx; return null } }
    const onChange = vi.fn()
    const props = { url: '/agui', plugins: [plugin], onConversationChange: onChange }
    const view = render(<ChatWidget {...props} conversationId={null} />)
    await screen.findByLabelText('Message the agent')
    const store = context!.store
    act(() => store.append([{ type: 'RUN_STARTED', threadId: 'created', runId: 'run' }]))
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('created'))
    view.rerender(<ChatWidget {...props} conversationId="created" />)
    expect(context!.store).toBe(store)
    // The activity poll is a single-row read that the open conversation takes as its baseline;
    // what must not happen is a replay.
    const calls = fetcher.mock.calls as unknown as [string][]
    expect(calls.filter(([url]) => !String(url).includes('/api/conversations/activity'))).toHaveLength(1)
})
