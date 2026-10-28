/**
 * The shares plugin's shell half: the owner's header action (Share, or Shared with faces), the
 * conversation list's Share reaching the same dialog, and the recipient's banner above the
 * transcript with its "Remove from my list".
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { SHARE_CONVERSATION_REQUEST, ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src/index'
import { initials, relativeDay } from '../src/people'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
    new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

function context(over: Partial<ChatPluginUiContext> = {}) {
    const header = document.createElement('div')
    const top = document.createElement('div')
    document.body.append(header, top)
    const store = new ChatStore({ url: 'http://api.test/agui' })
    store.append([
        { type: 'RUN_STARTED', threadId: 'c1', runId: 'run-1' },
        { type: 'RUN_FINISHED', threadId: 'c1', runId: 'run-1' },
    ])
    const ctx: ChatPluginUiContext = {
        apiUrl: 'http://api.test',
        authHeaders: { Authorization: 'Bearer t' },
        variant: 'full',
        store,
        uiConfig: { authEnabled: true } as ChatPluginUiContext['uiConfig'],
        scopes: null,
        featureConfig: { org_links: false },
        readOnly: false,
        sharedWithMe: false,
        openedConversation: null,
        slots: {
            headerActions: header,
            headerCenter: null,
            sidebar: null,
            menu: null,
            composerAbove: null,
            conversationTop: top,
            dock: null,
        },
        setFeedback: () => {},
        setSelection: () => {},
        setMessageActions: () => {},
        renderers: undefined,
        setSlashCommands: () => {},
        onAuthError: vi.fn(),
        shell: new ShellSurfaces(),
        openConversation: vi.fn(async () => false),
        refreshConversations: vi.fn(),
        newConversation: vi.fn(),
        conversationHref: (id) => `https://app/conversation/${id}`,
        ...over,
    }
    return { ctx, header, top }
}

const SHARES = {
    owner: { user_id: 'me', name: 'Szymon', email: 'szymon@acme.com' },
    shares: [
        { grantee_user_id: 'u1', name: 'Marta Zielińska', email: 'marta@acme.com', permission: 'read' },
        { grantee_user_id: 'u2', name: 'Piotr', email: 'piotr@acme.com', permission: 'read' },
    ],
    pending: [{ email: 'kasia@acme.com', permission: 'read' }],
    link: null,
}

describe('shares plugin', () => {
    const Ui = plugin.Ui!

    it('says who already has access on the header action', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(SHARES)))
        const { ctx, header } = context()
        render(<Ui ctx={ctx} />)
        const action = await screen.findByRole('button', { name: 'Shared with 3 people. Manage sharing' })
        expect(header.contains(action)).toBe(true)
        expect(action).toHaveTextContent('MZPIKAShared')
    })

    it('counts a live org link as shared', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ shares: [], pending: [], link: { token: 't', permission: 'read' } })))
        render(<Ui ctx={context().ctx} />)
        expect(
            await screen.findByRole('button', {
                name: 'Shared with anyone in your organization with the link. Manage sharing',
            })
        ).toBeInTheDocument()
    })

    it('offers plain Share on a conversation nobody else has', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ shares: [], pending: [], link: null })))
        render(<Ui ctx={context().ctx} />)
        expect(await screen.findByTestId('shares-header-action')).toHaveAccessibleName('Share')
    })

    it('opens its dialog for a conversation the list asks to share', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ shares: [], pending: [], link: null })))
        const { ctx } = context()
        render(<Ui ctx={ctx} />)
        await waitFor(() => expect(ctx.shell.canOpen(SHARE_CONVERSATION_REQUEST)).toBe(true))
        ctx.shell.requestOpen(SHARE_CONVERSATION_REQUEST, { conversationId: 'c9', title: 'Other chat' })
        expect(await screen.findByRole('dialog', { name: 'Share conversation' })).toHaveTextContent('Other chat')
    })

    it('shows no banner on a conversation reached only through the org link', () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(null, 204)))
        const { ctx, top } = context({
            sharedWithMe: true,
            readOnly: true,
            openedConversation: {
                id: 'c1',
                replay: { entries: [], feedback: new Map(), owned: false, permission: 'read', sharedBy: null, sharedAt: null },
            },
        })
        render(<Ui ctx={ctx} />)
        expect(top).toBeEmptyDOMElement()
    })

    it('tells a recipient who shared the conversation, and lets them drop it', async () => {
        const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => json(null, 204))
        vi.stubGlobal('fetch', fetchMock)
        const { ctx, top } = context({
            sharedWithMe: true,
            readOnly: true,
            openedConversation: {
                id: 'c1',
                replay: {
                    entries: [],
                    feedback: new Map(),
                    owned: false,
                    permission: 'read',
                    sharedBy: 'Marta Zielińska',
                    sharedAt: '2026-10-27T09:00:00+00:00',
                },
            },
        })
        render(<Ui ctx={ctx} />)
        expect(top).toHaveTextContent('Marta Zielińska shared this with you on')
        expect(screen.queryByTestId('shares-header-action')).toBeNull()

        fireEvent.click(screen.getByRole('button', { name: 'Remove from my list' }))
        await waitFor(() => expect(ctx.newConversation).toHaveBeenCalled())
        expect(String(fetchMock.mock.calls[0][0])).toContain('/api/conversations/shared?conversation_id=c1')
        expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: 'DELETE' })
        expect(ctx.refreshConversations).toHaveBeenCalled()
    })
})

describe('people', () => {
    it.each([
        ['Marta Zielińska', 'MZ'],
        ['anna.kowalska@acme.com', 'AK'],
        ['bob@acme.com', 'BO'],
    ])('initials of %s', (label, expected) => {
        expect(initials(label)).toBe(expected)
    })

    it('says when, in days', () => {
        const now = new Date(2026, 9, 28, 12)
        expect(relativeDay(new Date(2026, 9, 28, 8).toISOString(), now)).toBe('today')
        expect(relativeDay(new Date(2026, 9, 27, 8).toISOString(), now)).toBe('yesterday')
        expect(relativeDay(new Date(2026, 9, 25, 8).toISOString(), now)).toBe('3 days ago')
    })
})
