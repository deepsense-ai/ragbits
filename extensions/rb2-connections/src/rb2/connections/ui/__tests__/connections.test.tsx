/**
 * The connections plugin's wiring (ADR 0142): a workspace entry — reachable wherever the workspace
 * list is — that opens the connections list as a shell panel, instead of a whole panel portalled
 * into a rail that only exists at ≥1024px.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src/index'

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
        slots: { headerActions: null, headerCenter: null, sidebar: home, menu: null, composerAbove: null },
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

    it('adds a Connections entry to the workspace list that opens the list as a panel', async () => {
        const fetchMock = vi.fn(async () => json({ connections: STATUS }))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx, home } = context()
        render(<Ui ctx={ctx} />)

        const entry = screen.getByTestId('connections-workspace-item')
        expect(home.contains(entry)).toBe(true)
        expect(entry).toHaveTextContent('Connections')
        // Nothing is fetched until the user can see the list.
        expect(fetchMock).not.toHaveBeenCalled()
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
        const { ctx } = context({ slots: { headerActions: null, headerCenter: null, sidebar: null, menu, composerAbove: null } })
        render(<Ui ctx={ctx} />)
        expect(menu.contains(screen.getByTestId('connections-workspace-item'))).toBe(true)
    })

    it('offers nothing in the embedded variant or when the server declares no connections', () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ connections: STATUS })))
        const embedded = context({ variant: 'embedded' })
        const { unmount } = render(<Ui ctx={embedded.ctx} />)
        expect(screen.queryByTestId('connections-workspace-item')).toBeNull()
        unmount()

        const silent = context({ uiConfig: { connections: [] } as unknown as ChatPluginUiContext['uiConfig'] })
        render(<Ui ctx={silent.ctx} />)
        expect(screen.queryByTestId('connections-workspace-item')).toBeNull()
    })
})
