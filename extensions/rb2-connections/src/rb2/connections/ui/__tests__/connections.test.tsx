/**
 * The connections plugin's wiring (ADR 0142): a workspace entry — reachable wherever the workspace
 * list is — that opens the connections list as a shell panel, instead of a whole panel portalled
 * into a rail that only exists at ≥1024px. It counts what the user could still connect, and its
 * panel opens on `shell.requestOpen('connections.panel')` too (ADR 0176).
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore, type CustomItem } from '@ragbits/agui'
import { notifyConnectionsChanged } from '@ragbits/agui-react'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin, { ConnectionRequiredCard, continueMessage, parseConnectionRequest } from '../src/index'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const CATALOG = [{ id: 'google-calendar', displayName: 'Google Calendar', description: null }]
const STATUS = [
    { id: 'google-calendar', display_name: 'Google Calendar', description: null, connected: false, connectable: true, authorized: true },
]
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })

/** A plugin context the way the widget hands it: one workspace home mounted, one shell registry. */
const context = (over: Partial<ChatPluginUiContext> = {}): { ctx: ChatPluginUiContext; home: HTMLElement } => {
    const home = document.createElement('div')
    document.body.appendChild(home)
    const ctx: ChatPluginUiContext = {
        apiUrl: 'http://api.test',
        variant: 'full',
        store: new ChatStore({ url: 'http://api.test/agui' }),
        uiConfig: { connections: CATALOG } as unknown as ChatPluginUiContext['uiConfig'],
        scopes: null,
        featureConfig: {},
        readOnly: false,
        sharedWithMe: false,
        openedConversation: null,
        slots: { headerActions: null, headerCenter: null, sidebar: home, menu: null, composerAbove: null, dock: null },
        setFeedback: () => {},
        setSlashCommands: () => {},
        onAuthError: vi.fn(),
        shell: new ShellSurfaces(),
        openConversation: vi.fn(async () => false),
        ...over,
    }
    return { ctx, home }
}

describe('connections plugin', () => {
    const Ui = plugin.Ui!

    it('opens the panel when the page is opened with ?open=connections, and drops the param', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: STATUS })))
        window.history.replaceState(null, '', '/app?open=connections&keep=1#here')
        const { ctx } = context()
        render(<Ui ctx={ctx} />)

        await screen.findByTestId('connections-panel')
        expect(window.location.search).toBe('?keep=1')
        expect(window.location.hash).toBe('#here')
        window.history.replaceState(null, '', '/')
    })

    it('adds a Connections entry to the workspace list that opens the list as a panel', async () => {
        const fetchMock = vi.fn(async () => json({ connections: STATUS }))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx, home } = context()
        render(<Ui ctx={ctx} />)

        const entry = screen.getByTestId('connections-workspace-item')
        expect(home.contains(entry)).toBe(true)
        expect(entry).toHaveTextContent('Connections')
        // The entry reads the listing once for its count — the panel itself stays closed.
        await waitFor(() => expect(entry).toHaveTextContent('Connections1'))
        expect(fetchMock).toHaveBeenCalledOnce()
        expect(screen.queryByRole('dialog')).toBeNull()

        fireEvent.click(entry)
        const panel = await screen.findByTestId('connections-panel')
        expect(panel.parentElement).toHaveAttribute('data-surface', 'panel')
        expect(ctx.shell.current('panel')).toBe('connections.panel')
        expect(screen.getByRole('heading', { name: 'Connections' })).toBeInTheDocument()
        await waitFor(() => expect(screen.getByText('Google Calendar')).toBeInTheDocument())
        // The panel has its own title and close: the list's fold-away header stays off.
        expect(screen.queryByRole('button', { name: /connections/i, expanded: true })).toBeNull()

        fireEvent.keyDown(document, { key: 'Escape' })
        await waitFor(() => expect(screen.queryByTestId('connections-panel')).toBeNull())
        expect(ctx.shell.current('panel')).toBeNull()
    })

    it('lands in the overflow menu when the rail is down, so it is reachable at every width', () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: STATUS })))
        const menu = document.createElement('div')
        document.body.appendChild(menu)
        const { ctx } = context({ slots: { headerActions: null, headerCenter: null, sidebar: null, menu, composerAbove: null, dock: null } })
        render(<Ui ctx={ctx} />)
        expect(menu.contains(screen.getByTestId('connections-workspace-item'))).toBe(true)
    })

    it('offers nothing in the embedded variant or when the server declares no connections', () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: STATUS })))
        const embedded = context({ variant: 'embedded' })
        const { unmount } = render(<Ui ctx={embedded.ctx} />)
        expect(screen.queryByTestId('connections-workspace-item')).toBeNull()
        expect(embedded.ctx.shell.canOpen('connections.panel')).toBe(false)
        unmount()

        const silent = context({ uiConfig: { connections: [] } as unknown as ChatPluginUiContext['uiConfig'] })
        render(<Ui ctx={silent.ctx} />)
        expect(screen.queryByTestId('connections-workspace-item')).toBeNull()
        expect(silent.ctx.shell.canOpen('connections.panel')).toBe(false)
    })

    it('counts nothing once every connection the user may connect is connected', async () => {
        const fetchMock = vi.fn(async () => json({ connections: [{ ...STATUS[0], connected: true }] }))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx } = context()
        render(<Ui ctx={ctx} />)
        await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce())
        expect(screen.getByTestId('connections-workspace-item').querySelector('.agui-workspace-badge')).toBeNull()
    })

    it('opens its panel when another surface asks the shell for it', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: STATUS })))
        const { ctx } = context()
        render(<Ui ctx={ctx} />)

        expect(ctx.shell.canOpen('connections.panel')).toBe(true)
        act(() => {
            expect(ctx.shell.requestOpen('connections.panel')).toBe(true)
        })
        expect(await screen.findByTestId('connections-panel')).toBeInTheDocument()
    })

    it('leaves the entry, the panel and its open request to an application that turned the entry off', () => {
        const fetchMock = vi.fn(async () => json({ connections: STATUS }))
        vi.stubGlobal('fetch', fetchMock)
        window.history.replaceState(null, '', '/app?open=connections')
        const { ctx } = context({ featureConfig: { workspace_entry: false } })
        render(<Ui ctx={ctx} />)
        expect(screen.queryByTestId('connections-workspace-item')).toBeNull()
        expect(ctx.shell.canOpen('connections.panel')).toBe(false)
        expect(window.location.search).toBe('?open=connections')
        expect(fetchMock).not.toHaveBeenCalled()
        window.history.replaceState(null, '', '/')
    })

    it('registers the connect card for the connections.required event', () => {
        expect(plugin.renderers?.custom?.['connections.required']).toBe(ConnectionRequiredCard)
    })
})

describe('the connect card', () => {
    const Ui = plugin.Ui!
    const item = (data: unknown): CustomItem => ({ kind: 'custom', key: 'k', name: 'connections.required', data })
    const REQUEST = { connection_id: 'google-calendar', display_name: 'Google Calendar', tool_name: 'google-calendar__list' }

    function popupStub() {
        const popup = { closed: false, close: vi.fn(), location: { href: '' }, document: { write: vi.fn() } }
        vi.stubGlobal('open', vi.fn(() => popup))
        return popup
    }

    it('connects through the popup flow, then offers to continue the conversation', async () => {
        let connected = false
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) =>
                url.includes('/authorize')
                    ? json({ authorize_url: 'https://accounts.example/auth' })
                    : json({ connections: [{ ...STATUS[0], connected }] })
            )
        )
        const popup = popupStub()
        const { ctx } = context()
        const send = vi.spyOn(ctx.store, 'sendMessage').mockReturnValue(true)
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />)

        const card = screen.getByTestId('connection-required-card')
        expect(card).toHaveAttribute('data-state', 'required')
        fireEvent.click(await screen.findByRole('button', { name: 'Connect' }))
        expect(window.open).toHaveBeenCalledOnce()
        await waitFor(() => expect(popup.location.href).toBe('https://accounts.example/auth'))

        connected = true
        popup.closed = true
        await waitFor(() => expect(card).toHaveAttribute('data-state', 'connected'), { timeout: 2000 })
        fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
        expect(send).toHaveBeenCalledWith(continueMessage('Google Calendar'))
        expect(screen.queryByRole('button', { name: 'Continue' })).toBeNull()
    })

    it('shows an already connected connection without anything to click', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: [{ ...STATUS[0], connected: true }] })))
        const { ctx } = context()
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />)

        await waitFor(() =>
            expect(screen.getByTestId('connection-required-card')).toHaveAttribute('data-state', 'connected')
        )
        expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
        expect(screen.queryByRole('button', { name: 'Continue' })).toBeNull()
    })

    it('offers to continue on the page a same-tab consent returned to (ADR 0225)', async () => {
        window.sessionStorage.setItem('ragbits.connections.same-tab.google-calendar', '1')
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: [{ ...STATUS[0], connected: true }] })))
        const { ctx } = context()
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />)

        expect(await screen.findByRole('button', { name: 'Continue' })).toBeInTheDocument()
        expect(window.sessionStorage.getItem('ragbits.connections.same-tab.google-calendar')).toBeNull()
    })

    it('offers no Connect to a user the connection is not granted to', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: [{ ...STATUS[0], authorized: false }] })))
        const { ctx } = context()
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />)

        expect(await screen.findByText(/not available to you/)).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
    })

    it('a connect made in the card refreshes the entry count', async () => {
        let connected = false
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) =>
                url.includes('/authorize')
                    ? json({ authorize_url: 'https://accounts.example/auth' })
                    : json({ connections: [{ ...STATUS[0], connected }] })
            )
        )
        const popup = popupStub()
        const { ctx } = context()
        render(
            <>
                <Ui ctx={ctx} />
                <ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />
            </>
        )
        const entry = screen.getByTestId('connections-workspace-item')
        await waitFor(() => expect(entry).toHaveTextContent('Connections1'))

        fireEvent.click(await screen.findByRole('button', { name: 'Connect' }))
        await waitFor(() => expect(popup.location.href).not.toBe(''))
        connected = true
        popup.closed = true
        await waitFor(() => expect(entry).toHaveTextContent(/^Connections$/), { timeout: 2000 })
    })

    /** The listing answers with the connection connected or not, as `connected()` says at the time. */
    function serve(connected: () => boolean) {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) =>
                url.includes('/authorize')
                    ? json({ authorize_url: 'https://accounts.example/auth' })
                    : json({ connections: [{ ...STATUS[0], connected: connected() }] })
            )
        )
    }

    it('continues by itself, once, when connected from the card with autoContinue', async () => {
        let connected = false
        serve(() => connected)
        const popup = popupStub()
        const { ctx } = context()
        // The store refuses the first try (a reply still in flight) and takes the next.
        const send = vi.spyOn(ctx.store, 'sendMessage').mockReturnValueOnce(false).mockReturnValue(true)
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} autoContinue />)

        fireEvent.click(await screen.findByRole('button', { name: 'Connect' }))
        await waitFor(() => expect(popup.location.href).toBe('https://accounts.example/auth'))
        connected = true
        popup.closed = true
        await waitFor(() => expect(send).toHaveBeenCalled(), { timeout: 2000 })
        act(() => ctx.store.ingest({ type: 'CUSTOM', name: 'x', value: null }))

        await waitFor(() => expect(send).toHaveBeenCalledTimes(2))
        expect(send).toHaveBeenLastCalledWith(continueMessage('Google Calendar'))
        act(() => ctx.store.ingest({ type: 'CUSTOM', name: 'y', value: null }))
        expect(send).toHaveBeenCalledTimes(2)
        expect(screen.queryByRole('button', { name: 'Continue' })).toBeNull()
    })

    it('offers Continue and sends nothing unasked for a connection made elsewhere', async () => {
        let connected = false
        serve(() => connected)
        const { ctx } = context()
        const send = vi.spyOn(ctx.store, 'sendMessage').mockReturnValue(true)
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} autoContinue />)

        await screen.findByRole('button', { name: 'Connect' })
        connected = true
        act(() => notifyConnectionsChanged())

        const proceed = await screen.findByRole('button', { name: 'Continue' })
        expect(send).not.toHaveBeenCalled()
        fireEvent.click(proceed)
        expect(send).toHaveBeenCalledOnce()
    })

    it('sends nothing unasked after a consent from the card that did not connect', async () => {
        let connected = false
        serve(() => connected)
        const popup = popupStub()
        const { ctx } = context()
        const send = vi.spyOn(ctx.store, 'sendMessage').mockReturnValue(true)
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} autoContinue />)

        fireEvent.click(await screen.findByRole('button', { name: 'Connect' }))
        await waitFor(() => expect(popup.location.href).not.toBe(''))
        popup.closed = true
        await screen.findByRole('button', { name: 'Connect' }, { timeout: 2000 })
        await act(async () => notifyConnectionsChanged())

        connected = true
        await act(async () => notifyConnectionsChanged())

        await screen.findByRole('button', { name: 'Continue' })
        expect(send).not.toHaveBeenCalled()
    })

    it('settles once the continued reply has finished', async () => {
        let connected = false
        serve(() => connected)
        let state = { connection: 'idle', replyFinished: false, answersQueued: false }
        const listeners = new Set<() => void>()
        const update = (next: Partial<typeof state>) => {
            state = { ...state, ...next }
            listeners.forEach((listener) => listener())
        }
        const store = {
            getState: () => state,
            subscribe: (listener: () => void) => {
                listeners.add(listener)
                return () => listeners.delete(listener)
            },
            sendMessage: vi.fn(() => {
                update({ connection: 'streaming' })
                return true
            }),
        }
        const { ctx } = context({ store: store as unknown as ChatPluginUiContext['store'] })
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />)

        await screen.findByRole('button', { name: 'Connect' })
        connected = true
        await act(async () => notifyConnectionsChanged())
        fireEvent.click(await screen.findByRole('button', { name: 'Continue' }))

        const card = screen.getByTestId('connection-required-card')
        expect(store.sendMessage).toHaveBeenCalledOnce()
        expect(card).toHaveAttribute('data-state', 'continuing')
        act(() => update({ replyFinished: true }))
        expect(card).toHaveAttribute('data-state', 'continued')
        expect(screen.queryByRole('button')).toBeNull()
    })

    it('shows why the connections could not be read', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => {
                throw new Error('listing unavailable')
            })
        )
        const { ctx } = context()
        render(<ConnectionRequiredCard item={item(REQUEST)} ctx={ctx} />)

        expect(await screen.findByText(/listing unavailable/)).toBeInTheDocument()
    })

    it('ignores a payload it cannot act on', () => {
        const { ctx } = context()
        const { container } = render(<ConnectionRequiredCard item={item({ display_name: 'x' })} ctx={ctx} />)
        expect(container).toBeEmptyDOMElement()
        expect(parseConnectionRequest(REQUEST)).toEqual({
            connectionId: 'google-calendar',
            displayName: 'Google Calendar',
            toolName: 'google-calendar__list',
        })
    })
})
