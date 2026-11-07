import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin, { parseConfig } from '../src/index'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
})

describe('parseConfig', () => {
    it('reads the selection capability, absent on an older server', () => {
        expect(parseConfig({ enabled: true, selection: true }).selection).toBe(true)
        expect(parseConfig({ enabled: true }).selection).toBe(false)
        expect(parseConfig({ enabled: true, selection: 'yes' }).selection).toBe(false)
    })

    it('reads the per-answer action as on unless the server turned it off', () => {
        expect(parseConfig({ enabled: true }).messageAction).toBe(true)
        expect(parseConfig({ enabled: true, message_action: false }).messageAction).toBe(false)
    })

    it('reads the excerpt preview, published only where an excerpt is shared', () => {
        expect(parseConfig({ enabled: true, selection: true, excerpt_preview: true }).excerptPreview).toBe(true)
        expect(parseConfig({ enabled: true, selection: true }).excerptPreview).toBe(false)
    })
})

describe('against a server without selection', () => {
    it('keeps the all-or-nothing drawer and never sends message_ids', async () => {
        const header = document.createElement('div')
        document.body.appendChild(header)
        const store = new ChatStore({ url: 'http://api.test/agui' })
        vi.spyOn(store, 'getState').mockReturnValue({ conversation: { threadId: 'c9', runId: 'r1' } } as ReturnType<ChatStore['getState']>)
        const fetchMock = vi.fn(async () => new Response(JSON.stringify({ id: 1 }), { status: 201 }))
        vi.stubGlobal('fetch', fetchMock)
        const ctx = {
            apiUrl: 'http://api.test',
            variant: 'embedded',
            store,
            featureConfig: { enabled: true, kinds: ['bug', 'feedback'] },
            readOnly: false,
            sharedWithMe: false,
            slots: { headerActions: header, headerCenter: null, sidebar: null, menu: null, composerAbove: null },
            shell: new ShellSurfaces(),
            openConversation: vi.fn(),
        } as unknown as ChatPluginUiContext
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(screen.getByRole('button', { name: 'Report' }))
        expect(screen.getByRole('dialog', { name: 'Report a bug or share feedback' }).parentElement).toHaveAttribute('data-surface', 'drawer')
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'broken' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
        await waitFor(() => expect(fetchMock).toHaveBeenCalled())
        const calls = fetchMock.mock.calls as unknown as [string, RequestInit][]
        expect(JSON.parse(String(calls[0][1].body))).not.toHaveProperty('message_ids')
    })
})
