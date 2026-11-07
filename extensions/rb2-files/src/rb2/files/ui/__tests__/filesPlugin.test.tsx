/**
 * The files plugin's shell half (ADR 0142): a *Files* conversation action in the header — a count
 * of what the open conversation produced — that opens the list as a shell panel. Nothing is
 * offered without files, and nothing for a conversation shared with the caller.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src/index'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const FILE = {
    file_id: 'a'.repeat(32),
    name: 'report.docx',
    mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    size: 2048,
    page_count: 0,
    version: 1,
    parent_id: null,
    conversation_id: 'c1',
    download_url: `/api/files/${'a'.repeat(32)}`,
    page_urls: [],
    created_at: '2026-09-12T10:00:00+00:00',
    metadata: {},
}
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })

/** A plugin context the way the widget hands it: the header row mounted, a conversation open. */
const context = (over: Partial<ChatPluginUiContext> = {}): { ctx: ChatPluginUiContext; header: HTMLElement } => {
    const header = document.createElement('div')
    document.body.appendChild(header)
    const store = new ChatStore({ url: 'http://api.test/agui' })
    store.append([{ type: 'RUN_STARTED', threadId: 'c1', runId: 'run-1' }, { type: 'RUN_FINISHED', threadId: 'c1', runId: 'run-1' }])
    const ctx: ChatPluginUiContext = {
        apiUrl: 'http://api.test',
        variant: 'full',
        store,
        uiConfig: {} as ChatPluginUiContext['uiConfig'],
        scopes: null,
        featureConfig: { enabled: true },
        readOnly: false,
        sharedWithMe: false,
        openedConversation: null,
        slots: { headerActions: header, headerCenter: null, sidebar: null, menu: null, composerAbove: null, dock: null },
        setFeedback: () => {},
        setSlashCommands: () => {},
        onAuthError: vi.fn(),
        shell: new ShellSurfaces(),
        openConversation: vi.fn(async () => false),
        ...over,
    }
    return { ctx, header }
}

describe('files plugin', () => {
    const Ui = plugin.Ui!

    it('offers a counted Files action in the header that opens the list as a panel', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ files: [FILE] })))
        const { ctx, header } = context()
        render(<Ui ctx={ctx} />)

        const action = await screen.findByTestId('files-header-action')
        expect(header.contains(action)).toBe(true)
        expect(action).toHaveTextContent('Files')
        expect(action).toHaveTextContent('1')
        expect(ctx.slots.sidebar).toBeNull()
        expect(screen.queryByRole('dialog')).toBeNull()

        fireEvent.click(action)
        const panel = await screen.findByTestId('files-panel')
        expect(panel.parentElement).toHaveAttribute('data-surface', 'panel')
        expect(ctx.shell.current('panel')).toBe('files.panel')
        expect(screen.getByRole('heading', { name: 'Generated files' })).toBeInTheDocument()
        expect(screen.getByRole('link', { name: 'Download report.docx' })).toBeInTheDocument()

        fireEvent.keyDown(document, { key: 'Escape' })
        await waitFor(() => expect(screen.queryByTestId('files-panel')).toBeNull())
        expect(ctx.shell.current('panel')).toBeNull()
    })

    it('offers nothing while the conversation has no files', async () => {
        const fetchMock = vi.fn(async () => json({ files: [] }))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx } = context()
        render(<Ui ctx={ctx} />)
        await waitFor(() => expect(fetchMock).toHaveBeenCalled())
        expect(screen.queryByTestId('files-header-action')).toBeNull()
    })

    it('offers no action and asks nothing when the application turned the action off', () => {
        const fetchMock = vi.fn(async () => json({ files: [FILE] }))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx } = context({ featureConfig: { enabled: true, conversation_action: false } })
        render(<Ui ctx={ctx} />)
        expect(fetchMock).not.toHaveBeenCalled()
        expect(screen.queryByTestId('files-header-action')).toBeNull()
        expect(plugin.renderers?.custom).toBeDefined()
    })

    it('offers nothing for a conversation shared with the caller, and never asks the server', async () => {
        const fetchMock = vi.fn(async () => json({ files: [FILE] }))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx } = context({ sharedWithMe: true })
        render(<Ui ctx={ctx} />)
        await act(async () => {})
        expect(fetchMock).not.toHaveBeenCalled()
        expect(screen.queryByTestId('files-header-action')).toBeNull()
    })
})
