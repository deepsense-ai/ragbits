import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
    HistoryClient,
    type ConversationListing,
    type ConversationSection,
    type ConversationSummary,
} from '@ragbits/agui'
import { ConversationSidebar } from '@ragbits/agui-react'

afterEach(cleanup)

function row(id: string, overrides: Partial<ConversationSummary> = {}): ConversationSummary {
    return {
        conversationId: id,
        title: id,
        sdk: 'stub',
        status: 'active',
        createdAt: null,
        updatedAt: null,
        owned: true,
        sharedBy: null,
        permission: 'write',
        unseen: false,
        sharedWith: 0,
        orgLink: false,
        parentConversationId: null,
        ...overrides,
    }
}

function section(overrides: Partial<ConversationSection> = {}): ConversationSection {
    return {
        id: 'reports',
        title: 'Reports',
        conversations: [row('excerpt-1', { title: 'Excerpt one' })],
        actions: ['delete'],
        deleteHint: 'Reviewers lose access.',
        placement: 'after_owned',
        collapsible: false,
        collapsed: false,
        searchable: false,
        ...overrides,
    }
}

function fakeClient(listing: Partial<ConversationListing>): HistoryClient {
    const full = { conversations: [], sections: [], ...listing }
    return {
        list: async () => full.conversations,
        listWithSections: async () => full,
        delete: vi.fn(async () => undefined),
        rename: vi.fn(async (_id: string, title: string) => ({ title })),
    } as unknown as HistoryClient
}

const openMenu = (label: string) => fireEvent.click(screen.getByRole('button', { name: `Actions for ${label}` }))

function renderSidebar(client: HistoryClient, extra: Partial<Parameters<typeof ConversationSidebar>[0]> = {}) {
    return render(<ConversationSidebar client={client} onSelect={() => {}} onDeleted={() => {}} {...extra} />)
}

describe('ConversationSidebar sections', () => {
    it('renders a section with its title and rows between the owned list and shared with you', async () => {
        const client = fakeClient({
            conversations: [row('mine'), row('theirs', { owned: false, sharedBy: 'alice' })],
            sections: [section()],
        })
        const { container } = renderSidebar(client)

        await screen.findByText('Excerpt one')
        const headings = [...container.querySelectorAll('.agui-sidebar-section')].map((el) => el.textContent)
        expect(headings).toEqual(['conversations1', 'Reports', 'shared with you1'])
        expect(screen.getByRole('list', { name: 'Reports' })).toContainElement(screen.getByText('Excerpt one'))
        expect(screen.getByRole('list', { name: 'Reports' })).not.toContainElement(screen.getByText('mine'))
    })

    it('keeps a section placed after shared with you in the scrolling list, above the shared block', async () => {
        const client = fakeClient({
            conversations: [row('mine'), row('theirs', { owned: false, sharedBy: 'alice' })],
            sections: [section({ placement: 'after_shared' })],
        })
        const { container } = renderSidebar(client)

        await screen.findByText('Excerpt one')
        const headings = [...container.querySelectorAll('.agui-sidebar-section')].map((el) => el.textContent)
        expect(headings).toEqual(['conversations1', 'Reports', 'shared with you1'])
    })

    it('renders only the owned list and "shared with you" when the server sends no sections', async () => {
        const rows = [row('mine'), row('theirs', { owned: false, sharedBy: 'alice' })]
        const { container } = renderSidebar(fakeClient({ conversations: rows, sections: [] }))
        await screen.findByText('mine')
        expect(screen.getByText('theirs')).toBeTruthy()
        const headings = [...container.querySelectorAll('.agui-sidebar-section')].map((el) => el.textContent)
        expect(headings).toEqual(['conversations1', 'shared with you1'])
    })

    it('does not render a section without rows, and does not call the list empty because of one', async () => {
        const { container } = renderSidebar(fakeClient({ sections: [section({ conversations: [] })] }))

        await screen.findByText('No conversations yet.')
        expect(container.querySelector('.agui-sidebar-section')).toBeNull()
    })

    it('shows no empty-list message when only a section has rows', async () => {
        renderSidebar(fakeClient({ sections: [section()] }))

        await screen.findByText('Excerpt one')
        expect(screen.queryByText('No conversations yet.')).toBeNull()
    })

    it('offers only the actions the section allows', async () => {
        const onRenamed = vi.fn()
        const onShare = vi.fn()
        renderSidebar(fakeClient({ conversations: [row('mine')], sections: [section()] }), { onRenamed, onShare })
        await screen.findByText('Excerpt one')

        openMenu('Excerpt one')
        expect(screen.getAllByRole('menuitem').map((el) => el.getAttribute('aria-label'))).toEqual([
            'Delete Excerpt one',
        ])
        fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
        fireEvent.pointerDown(document.body)

        openMenu('mine')
        expect(screen.getAllByRole('menuitem').map((el) => el.getAttribute('aria-label'))).toEqual([
            'Share mine',
            'Rename mine',
            'Delete mine',
        ])
    })

    it('ignores actions the host has not enabled, and has no menu when none is left', async () => {
        renderSidebar(fakeClient({ sections: [section({ actions: ['rename'] })] }))
        await screen.findByText('Excerpt one')

        expect(screen.queryByRole('button', { name: 'Actions for Excerpt one' })).toBeNull()
    })

    it('confirms a delete with the section hint, deletes through the client and removes the row', async () => {
        const client = fakeClient({ conversations: [row('mine')], sections: [section()] })
        const onDeleted = vi.fn()
        const { container } = renderSidebar(client, { onDeleted })
        await screen.findByText('Excerpt one')

        openMenu('Excerpt one')
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete Excerpt one' }))
        expect(client.delete).not.toHaveBeenCalled()
        expect(screen.getByText('Reviewers lose access.')).toBeInTheDocument()

        fireEvent.click(screen.getByRole('menuitem', { name: /confirm deleting excerpt one/i }))
        await waitFor(() => expect(client.delete).toHaveBeenCalledWith('excerpt-1'))
        expect(onDeleted).toHaveBeenCalledWith('excerpt-1')
        expect(screen.queryByText('Excerpt one')).toBeNull()
        expect(screen.getByText('mine')).toBeInTheDocument()
        expect(container.querySelectorAll('.agui-sidebar-section')).toHaveLength(1) // only the owned list's own
    })

    it('describes the armed delete by its hint even when the conversation id is no valid DOM id', async () => {
        // Thread ids are the client's choice: one with a space would split an id-derived reference.
        const conversations = [row('my report', { title: 'Excerpt one' })]
        renderSidebar(fakeClient({ sections: [section({ conversations })] }), { onDeleted: () => {} })
        await screen.findByText('Excerpt one')

        openMenu('Excerpt one')
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete Excerpt one' }))
        expect(screen.getByRole('menuitem', { name: /confirm deleting excerpt one/i })).toHaveAccessibleDescription(
            'Reviewers lose access.'
        )
    })

    it('shows no hint on the owned list, and marks the open and busy rows in a section like any other', async () => {
        const client = fakeClient({ conversations: [row('mine')], sections: [section()] })
        renderSidebar(client, { activeId: 'excerpt-1', busyIds: ['excerpt-1'] })
        await screen.findByText('Excerpt one')

        expect(screen.getByText('Excerpt one').closest('button')).toHaveAttribute('data-active', 'true')
        expect(screen.getByRole('img', { name: 'still answering' })).toBeInTheDocument()

        openMenu('mine')
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete mine' }))
        expect(screen.queryByText('Reviewers lose access.')).toBeNull()
    })

    it('opens a section row through onSelect', async () => {
        const onSelect = vi.fn()
        renderSidebar(fakeClient({ sections: [section()] }), { onSelect })

        fireEvent.click(await screen.findByText('Excerpt one'))
        expect(onSelect).toHaveBeenCalledWith('excerpt-1')
    })
})

describe('a section from the server, through the real HistoryClient', () => {
    it('shows, deletes through DELETE /api/conversations and leaves the owned list alone', async () => {
        const sectionRows = [{ conversation_id: 'x1', title: 'Contributed', owned: true }]
        const calls: string[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                if (init?.method === 'DELETE') {
                    calls.push(url)
                    sectionRows.length = 0
                    return new Response(null, { status: 204 })
                }
                if (url.includes('/dependents')) {
                    return new Response(JSON.stringify({ dependents: [], fingerprint: 'f0' }), { status: 200 })
                }
                return new Response(
                    JSON.stringify({
                        conversations: [{ conversation_id: 'c1', title: 'Plain', owned: true }],
                        sections: [{ id: 'extra', title: 'Extra', conversations: sectionRows }],
                    }),
                    { status: 200 }
                )
            })
        )
        try {
            renderSidebar(new HistoryClient({ baseUrl: 'http://x' }))
            await screen.findByText('Contributed')

            openMenu('Contributed')
            fireEvent.click(screen.getByRole('menuitem', { name: 'Delete Contributed' }))
            // The confirmation waits for the server to say the row has no dependents.
            const confirmButton = screen.getByRole('menuitem', { name: /confirm deleting/i })
            await waitFor(() => expect(confirmButton).not.toHaveAttribute('aria-disabled'))
            fireEvent.click(confirmButton)

            await waitFor(() => expect(screen.queryByText('Contributed')).toBeNull())
            expect(calls).toEqual(['http://x/api/conversations?conversation_id=x1'])
            expect(screen.getByText('Plain')).toBeInTheDocument()
        } finally {
            vi.unstubAllGlobals()
        }
    })
})

function memoryStorage(initial: Record<string, string> = {}): Storage {
    const data = new Map(Object.entries(initial))
    return {
        getItem: (key: string) => data.get(key) ?? null,
        setItem: (key: string, value: string) => void data.set(key, value),
        removeItem: (key: string) => void data.delete(key),
        clear: () => data.clear(),
        key: (index: number) => [...data.keys()][index] ?? null,
        get length() {
            return data.size
        },
    }
}

const KEY = 'agui.sidebarSection.reports.collapsed'
const folded = (overrides: Partial<ConversationSection> = {}) =>
    section({ collapsible: true, collapsed: true, ...overrides })
const toggle = () => screen.getByRole('button', { name: /^Reports/ })

describe('a collapsible section', () => {
    beforeEach(() => {
        vi.stubGlobal('localStorage', memoryStorage())
    })
    afterEach(() => vi.unstubAllGlobals())

    it('starts collapsed when the server says so, with its count and no reachable rows', async () => {
        renderSidebar(fakeClient({ conversations: [row('mine')], sections: [folded()] }))
        await screen.findByText('mine')

        expect(toggle()).toHaveAttribute('aria-expanded', 'false')
        expect(toggle()).toHaveTextContent('1')
        expect(screen.queryByText('Excerpt one')).toBeNull()
        expect(screen.queryByRole('button', { name: /Actions for Excerpt one/ })).toBeNull()
        expect(document.getElementById(toggle().getAttribute('aria-controls')!)).toBeInTheDocument()
    })

    it('starts expanded when the server says collapsed is false', async () => {
        renderSidebar(fakeClient({ sections: [folded({ collapsed: false })] }))

        await screen.findByText('Excerpt one')
        expect(toggle()).toHaveAttribute('aria-expanded', 'true')
    })

    it('toggles on click and keeps its rows working once expanded', async () => {
        const client = fakeClient({ sections: [folded()] })
        const onDeleted = vi.fn()
        renderSidebar(client, { onDeleted, busyIds: ['excerpt-1'] })
        await screen.findByRole('button', { name: /^Reports/ })

        fireEvent.click(toggle())
        expect(toggle()).toHaveAttribute('aria-expanded', 'true')
        expect(screen.getByRole('img', { name: 'still answering' })).toBeInTheDocument()

        openMenu('Excerpt one')
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete Excerpt one' }))
        expect(screen.getByText('Reviewers lose access.')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('menuitem', { name: /confirm deleting/i }))
        await waitFor(() => expect(onDeleted).toHaveBeenCalledWith('excerpt-1'))
        expect(screen.queryByRole('button', { name: /^Reports/ })).toBeNull()
    })

    it('is a real button: focusable, and Enter/Space are its native toggle', async () => {
        renderSidebar(fakeClient({ sections: [folded()] }))
        const button = await screen.findByRole('button', { name: /^Reports/ })

        expect(button.tagName).toBe('BUTTON')
        expect(button).toHaveAttribute('type', 'button')
        button.focus()
        expect(button).toHaveFocus()
    })

    it('remembers the reader\'s choice across a remount, and it beats the server default', async () => {
        const first = renderSidebar(fakeClient({ sections: [folded()] }))
        fireEvent.click(await screen.findByRole('button', { name: /^Reports/ }))
        expect(localStorage.getItem(KEY)).toBe('0')
        first.unmount()

        renderSidebar(fakeClient({ sections: [folded()] }))
        await screen.findByText('Excerpt one')
        expect(toggle()).toHaveAttribute('aria-expanded', 'true')
    })

    it('lets a stored fold beat a server default of expanded', async () => {
        vi.stubGlobal('localStorage', memoryStorage({ [KEY]: '1' }))
        renderSidebar(fakeClient({ sections: [folded({ collapsed: false })] }))

        await screen.findByRole('button', { name: /^Reports/ })
        expect(toggle()).toHaveAttribute('aria-expanded', 'false')
        expect(screen.queryByText('Excerpt one')).toBeNull()
    })

    it('opens for the active conversation without persisting, and closes again when it leaves', async () => {
        const client = fakeClient({ sections: [folded()] })
        const view = renderSidebar(client, { activeId: 'excerpt-1' })
        await screen.findByText('Excerpt one')

        expect(toggle()).toHaveAttribute('aria-expanded', 'true')
        fireEvent.click(toggle()) // held open: the click changes nothing and stores nothing
        expect(toggle()).toHaveAttribute('aria-expanded', 'true')
        expect(localStorage.getItem(KEY)).toBeNull()

        view.rerender(<ConversationSidebar client={client} onSelect={() => {}} onDeleted={() => {}} activeId="mine" />)
        await waitFor(() => expect(toggle()).toHaveAttribute('aria-expanded', 'false'))
    })

    it('works with no storage at all', async () => {
        vi.stubGlobal('localStorage', {
            getItem: () => {
                throw new Error('denied')
            },
            setItem: () => {
                throw new Error('denied')
            },
        })
        renderSidebar(fakeClient({ sections: [folded()] }))
        await screen.findByRole('button', { name: /^Reports/ })
        expect(toggle()).toHaveAttribute('aria-expanded', 'false')

        fireEvent.click(toggle())
        expect(await screen.findByText('Excerpt one')).toBeInTheDocument()
    })

    it('leaves a non-collapsible section as a plain heading', async () => {
        const { container } = renderSidebar(fakeClient({ sections: [section()] }))
        await screen.findByText('Excerpt one')

        expect(screen.queryByRole('button', { name: /^Reports/ })).toBeNull()
        expect(container.querySelector('.agui-sidebar-section')?.tagName).toBe('SPAN')
    })
})

describe('a section holding shared, open or oddly named rows', () => {
    beforeEach(() => {
        vi.stubGlobal('localStorage', memoryStorage())
    })
    afterEach(() => vi.unstubAllGlobals())

    it('renders a shared row in a section as a shared row: no owner menu, its sharer named', async () => {
        const shared = row('theirs', { title: 'Their report', owned: false, sharedBy: 'alice', permission: 'read', unseen: true })
        renderSidebar(fakeClient({ sections: [section({ conversations: [shared] })] }), {
            onRenamed: vi.fn(),
            onShare: vi.fn(),
        })
        await screen.findByText('Their report')

        expect(screen.queryByRole('button', { name: 'Actions for Their report' })).toBeNull()
        expect(screen.getByText('alice')).toBeInTheDocument()
        expect(screen.getByRole('img', { name: 'new share' })).toBeInTheDocument()
    })

    it('stores nothing when an expanded section holding the open conversation is clicked', async () => {
        renderSidebar(fakeClient({ sections: [folded({ collapsed: false })] }), { activeId: 'excerpt-1' })
        await screen.findByText('Excerpt one')

        fireEvent.click(toggle())
        expect(toggle()).toHaveAttribute('aria-expanded', 'true')
        expect(localStorage.getItem(KEY)).toBeNull()
    })

    it('closes a row menu when its section folds because the open conversation left it', async () => {
        const client = fakeClient({ conversations: [row('mine')], sections: [folded()] })
        const view = renderSidebar(client, { activeId: 'excerpt-1' })
        await screen.findByText('Excerpt one')
        openMenu('Excerpt one')
        expect(screen.getByRole('menu')).toBeInTheDocument()

        view.rerender(<ConversationSidebar client={client} onSelect={() => {}} onDeleted={() => {}} activeId="mine" />)
        await waitFor(() => expect(toggle()).toHaveAttribute('aria-expanded', 'false'))
        expect(screen.queryByRole('menu')).toBeNull()
    })

    it('points aria-controls at a single id token even when the section id has a space', async () => {
        renderSidebar(fakeClient({ sections: [folded({ id: 'my reports' })] }))
        await screen.findByRole('button', { name: /^Reports/ })

        const controls = toggle().getAttribute('aria-controls')!
        expect(controls).not.toMatch(/\s/)
        expect(document.getElementById(controls)).toBeInTheDocument()
    })
})
