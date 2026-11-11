import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
    HistoryApiError,
    HistoryClient,
    type ConversationListing,
    type ConversationSummary,
    type DependentConversation,
    type DependentsListing,
} from '@ragbits/agui'
import { ConversationSidebar, defaultDependentsCopy } from '@ragbits/agui-react'

afterEach(cleanup)

function row(id: string, title = id): ConversationSummary {
    return {
        conversationId: id,
        title,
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
    }
}

const excerpt = (id: string, title: string | null = id): DependentConversation => ({
    conversation_id: id,
    kind: 'report_excerpt',
    title,
})

/** A server in miniature: the Reports section lists the source's excerpts, and a delete with the
 *  flag takes them out in the same call, as the real erase does. */
function fakeServer(excerpts: DependentConversation[], overrides: Partial<Record<string, unknown>> = {}) {
    const state = { owned: [row('mine'), row('other')], excerpts: [...excerpts] }
    const listing = (): ConversationListing => ({
        conversations: state.owned,
        sections: [
            {
                id: 'reports',
                title: 'Reports',
                conversations: state.excerpts.map((e) => row(e.conversation_id, e.title ?? undefined)),
                actions: ['delete'],
                deleteHint: 'Reviewers lose access.',
                placement: 'after_owned',
                collapsible: false,
                collapsed: false,
                searchable: false,
            },
        ],
    })
    const client = {
        list: async () => listing().conversations,
        listWithSections: async () => listing(),
        dependentsListing: vi.fn(async (id: string) => ({
            dependents: id === 'mine' ? [...state.excerpts] : [],
            fingerprint: `fp-${id}`,
        })),
        delete: vi.fn(async (id: string, options?: { withDependents?: DependentsListing }) => {
            state.owned = state.owned.filter((r) => r.conversationId !== id)
            state.excerpts = state.excerpts.filter((e) => e.conversation_id !== id)
            if (options?.withDependents) state.excerpts = []
        }),
        ...overrides,
    }
    return client as unknown as HistoryClient & { dependentsListing: ReturnType<typeof vi.fn>; delete: ReturnType<typeof vi.fn> }
}

const renderSidebar = (client: HistoryClient, extra: Partial<Parameters<typeof ConversationSidebar>[0]> = {}) =>
    render(<ConversationSidebar client={client} onSelect={() => {}} onDeleted={() => {}} {...extra} />)

const arm = async (label = 'mine') => {
    fireEvent.click(await screen.findByRole('button', { name: `Actions for ${label}` }))
    fireEvent.click(screen.getByRole('menuitem', { name: `Delete ${label}` }))
}
/** Confirms once the server has said what the delete would take along: until then it waits. */
const confirm = async (label = 'mine') => {
    const button = screen.getByRole('menuitem', { name: `Confirm deleting ${label}` })
    await waitFor(() => expect(button).not.toHaveAttribute('aria-disabled'))
    fireEvent.click(button)
}
const tickbox = () => screen.findByRole('menuitemcheckbox', { name: /also delete/i })

describe('delete with dependents', () => {
    it('shows no question when the conversation has none, and the armed menu is what it was before', async () => {
        const client = fakeServer([])
        renderSidebar(client)
        await arm()
        await waitFor(() => expect(screen.queryByText(/checking for related conversations/i)).toBeNull())
        expect(client.dependentsListing).toHaveBeenCalled()
        expect(screen.queryByRole('menuitemcheckbox')).toBeNull()
        // React's generated ids differ between two mounts; everything else must not.
        const markup = () => document.body.innerHTML.replace(/_r_\w+_/g, '_r_')
        const armed = markup()
        cleanup()

        renderSidebar(fakeServer([], { dependentsListing: undefined }))
        await arm()
        expect(markup()).toBe(armed)
    })

    it('deletes with the plain call when there is nothing to ask', async () => {
        const client = fakeServer([])
        const onDeleted = vi.fn()
        renderSidebar(client, { onDeleted })
        await arm()
        await confirm()

        await waitFor(() => expect(onDeleted).toHaveBeenCalledWith('mine'))
        expect(client.delete).toHaveBeenCalledWith('mine')
        expect(onDeleted).toHaveBeenCalledTimes(1)
    })

    it('asks with the box unticked, naming what stays', async () => {
        renderSidebar(fakeServer([excerpt('e1', 'Report: Tokyo')]))
        await arm()

        const box = await tickbox()
        expect(box).toHaveAttribute('aria-checked', 'false')
        expect(screen.getByRole('menu')).toHaveTextContent('Report: Tokyo')
        expect(screen.getByText(/reviewers keep access/i)).toBeInTheDocument()
    })

    it('unticked: deletes only the source and leaves the excerpt in the Reports section', async () => {
        const client = fakeServer([excerpt('e1', 'Report: Tokyo')])
        const onDeleted = vi.fn()
        renderSidebar(client, { onDeleted })
        await arm()
        await tickbox()
        await confirm()

        await waitFor(() => expect(onDeleted).toHaveBeenCalledWith('mine'))
        expect(client.delete).toHaveBeenCalledWith('mine')
        expect(onDeleted).toHaveBeenCalledTimes(1)
        expect(screen.queryByRole('button', { name: 'mine' })).toBeNull()
        expect(screen.getByRole('list', { name: 'Reports' })).toHaveTextContent('Report: Tokyo')
    })

    it('ticked: asks the server to erase the dependents too, and both lists update', async () => {
        const client = fakeServer([excerpt('e1', 'Report: Tokyo')])
        const onDeleted = vi.fn()
        renderSidebar(client, { onDeleted })
        await arm()
        fireEvent.click(await tickbox())
        expect(screen.getByRole('menuitemcheckbox', { name: /also delete/i })).toHaveAttribute('aria-checked', 'true')
        const consequence = screen.getByRole('menuitem', { name: /confirm deleting mine/i }).getAttribute('aria-describedby')
        expect(document.getElementById(consequence ?? '')).toHaveTextContent('Reviewers lose access.')
        await confirm()

        await waitFor(() => expect(screen.queryByRole('list', { name: 'Reports' })).toBeNull())
        expect(client.delete).toHaveBeenCalledWith('mine', { withDependents: expect.objectContaining({ fingerprint: 'fp-mine' }) })
        expect(onDeleted.mock.calls.map(([id]) => id).sort()).toEqual(['e1', 'mine'])
        expect(screen.getByText('other')).toBeInTheDocument()
    })

    it('lists three titles and counts the rest', async () => {
        const many = ['a', 'b', 'c', 'd', 'e'].map((id) => excerpt(id, `Excerpt ${id}`))
        renderSidebar(fakeServer(many))
        await arm()

        expect(await screen.findByRole('menuitemcheckbox', { name: /also delete the 5 report excerpts/i })).toBeInTheDocument()
        expect(screen.getByRole('menu')).toHaveTextContent('Excerpt c')
        expect(screen.getByRole('menu')).not.toHaveTextContent('Excerpt d')
        expect(screen.getByText('and 2 more')).toBeInTheDocument()
    })

    it('falls back to the plain delete, quietly, when asking fails', async () => {
        const client = fakeServer([excerpt('e1')], { dependentsListing: vi.fn(async () => { throw new HistoryApiError(500, 'boom') }) })
        renderSidebar(client)
        await arm()
        await waitFor(() => expect(client.dependentsListing).toHaveBeenCalled())
        await confirm()

        await waitFor(() => expect(client.delete).toHaveBeenCalledWith('mine'))
        expect(screen.queryByRole('menuitemcheckbox')).toBeNull()
        expect(document.querySelector('.agui-sidebar-error')).toBeNull()
    })

    it('keeps the row and shows the error when the delete fails', async () => {
        const client = fakeServer([excerpt('e1')], { delete: vi.fn(async () => { throw new Error('DELETE failed: HTTP 500') }) })
        const onDeleted = vi.fn()
        renderSidebar(client, { onDeleted })
        await arm()
        fireEvent.click(await tickbox())
        await confirm()

        expect(await screen.findByText('DELETE failed: HTTP 500')).toBeInTheDocument()
        expect(screen.getByText('mine')).toBeInTheDocument()
        expect(onDeleted).not.toHaveBeenCalled()
    })

    it('says plainly that nothing was deleted when the server refuses the erase, and keeps the confirmation', async () => {
        const client = fakeServer([excerpt('e1')], { delete: vi.fn(async () => { throw new HistoryApiError(409, 'HTTP 409') }) })
        renderSidebar(client)
        await arm()
        fireEvent.click(await tickbox())
        await confirm()

        expect(await screen.findByText(/nothing was deleted/i)).toBeInTheDocument()
        expect(screen.queryByText(/409/)).toBeNull()
        expect(screen.getByText('mine')).toBeInTheDocument()
        // Still armed, asked again, and unticked: the owner answers anew.
        expect(screen.getByRole('menuitem', { name: /confirm deleting mine/i })).toBeInTheDocument()
        expect(await tickbox()).toHaveAttribute('aria-checked', 'false')
        expect(client.dependentsListing).toHaveBeenCalledTimes(2)
    })

    it('after a refusal because the set changed, says so and lists the new set', async () => {
        const listings = [
            { dependents: [excerpt('e1', 'Old excerpt')], fingerprint: 'fp-1' },
            { dependents: [excerpt('e1', 'Old excerpt'), excerpt('e2', 'New excerpt')], fingerprint: 'fp-2' },
        ]
        const client = fakeServer([], {
            dependentsListing: vi.fn(async () => listings.shift() ?? listings[0]),
            delete: vi.fn(async () => {
                throw new HistoryApiError(409, 'the derived conversations changed since they were listed; nothing was erased')
            }),
        })
        renderSidebar(client)
        await arm()
        fireEvent.click(await tickbox())
        await confirm()

        expect(await screen.findByText(/related conversations changed\. check the list and confirm again/i)).toBeInTheDocument()
        expect(await screen.findByRole('menuitemcheckbox', { name: /also delete the 2 report excerpts/i })).toHaveAttribute('aria-checked', 'false')
        expect(screen.getByRole('menu')).toHaveTextContent('New excerpt')
    })

    it('after a refusal the set cannot go along, gives the server reason and leaves the plain delete', async () => {
        let asked = 0
        const client = fakeServer([], {
            dependentsListing: vi.fn(async () => {
                asked += 1
                if (asked === 1) return { dependents: [excerpt('e1')], fingerprint: 'fp-1' }
                throw new HistoryApiError(409, 'a dependent conversation belongs to someone else')
            }),
            delete: vi.fn(async () => { throw new HistoryApiError(409, 'refused') }),
        })
        renderSidebar(client)
        await arm()
        fireEvent.click(await tickbox())
        await confirm()

        expect(await screen.findByText('Nothing was deleted: a dependent conversation belongs to someone else.')).toBeInTheDocument()
        await waitFor(() => expect(screen.queryByRole('menuitemcheckbox')).toBeNull())
        expect(screen.getByRole('menuitem', { name: /confirm deleting mine/i })).not.toHaveAttribute('aria-disabled')
    })

    it('waits for the answer before the delete can go, and sends one delete for a double click', async () => {
        let answer!: (listing: DependentsListing) => void
        const client = fakeServer([], { dependentsListing: vi.fn(() => new Promise<DependentsListing>((resolve) => { answer = resolve })) })
        renderSidebar(client)
        await arm()
        const confirmButton = screen.getByRole('menuitem', { name: /confirm deleting mine/i })

        expect(confirmButton).toHaveAttribute('aria-disabled', 'true')
        expect(document.getElementById(confirmButton.getAttribute('aria-describedby') ?? '')).toHaveTextContent(/checking for related conversations/i)
        fireEvent.click(confirmButton)
        expect(client.delete).not.toHaveBeenCalled()

        await act(async () => answer({ dependents: [excerpt('e1')], fingerprint: 'fp' }))
        expect(await tickbox()).toHaveAttribute('aria-checked', 'false')
        fireEvent.click(confirmButton)
        fireEvent.click(confirmButton)
        await waitFor(() => expect(client.delete).toHaveBeenCalledWith('mine'))
        expect(client.delete).toHaveBeenCalledTimes(1)
    })

    it('lets the plain delete stand when the server is slow to answer, and still asks if it does', async () => {
        let answer!: (listing: DependentsListing) => void
        const client = fakeServer([], { dependentsListing: vi.fn(() => new Promise<DependentsListing>((resolve) => { answer = resolve })) })
        renderSidebar(client)
        fireEvent.click(await screen.findByRole('button', { name: 'Actions for mine' }))
        vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
        try {
            fireEvent.click(screen.getByRole('menuitem', { name: 'Delete mine' }))
            const confirmButton = screen.getByRole('menuitem', { name: /confirm deleting mine/i })
            expect(confirmButton).toHaveAttribute('aria-disabled', 'true')
            act(() => vi.advanceTimersByTime(5000))
            expect(confirmButton).not.toHaveAttribute('aria-disabled')
        } finally {
            vi.useRealTimers()
        }
        await act(async () => answer({ dependents: [excerpt('e1')], fingerprint: 'fp' }))
        expect(await tickbox()).toBeInTheDocument()
    })

    it('never shows an earlier row\'s late answer against the row armed now', async () => {
        let answerMine!: (listing: DependentsListing) => void
        const client = fakeServer([], {
            dependentsListing: vi.fn((id: string) =>
                id === 'mine'
                    ? new Promise<DependentsListing>((resolve) => { answerMine = resolve })
                    : Promise.resolve({ dependents: [excerpt('o1', 'Other excerpt')], fingerprint: 'fp-other' })
            ),
        })
        renderSidebar(client)
        await arm('mine')
        fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
        await arm('other')
        fireEvent.click(await tickbox())

        await act(async () => answerMine({ dependents: [excerpt('m1')], fingerprint: 'fp-mine' }))
        expect(screen.getByRole('menuitemcheckbox', { name: /also delete/i })).toHaveAttribute('aria-checked', 'true')
        await confirm('other')
        await waitFor(() => expect(client.delete).toHaveBeenCalledWith('other', { withDependents: expect.objectContaining({ fingerprint: 'fp-other' }) }))
    })

    it('reloads after an erase through the same load as a refresh, so an older answer never wins', async () => {
        const client = fakeServer([excerpt('e1')])
        let reload!: (listing: ConversationListing) => void
        let loads = 0
        const fresh: ConversationListing = { conversations: [row('fresh')], sections: [] }
        const first = client.listWithSections
        client.listWithSections = vi.fn(() => {
            loads += 1
            if (loads === 1) return first()
            if (loads === 2) return new Promise<ConversationListing>((resolve) => { reload = resolve })
            return Promise.resolve(fresh)
        })
        const { rerender } = render(<ConversationSidebar client={client} refreshKey="0" onSelect={() => {}} onDeleted={() => {}} />)
        await arm()
        fireEvent.click(await tickbox())
        await confirm()
        await waitFor(() => expect(loads).toBe(2))

        rerender(<ConversationSidebar client={client} refreshKey="1" onSelect={() => {}} onDeleted={() => {}} />)
        expect(await screen.findByText('fresh')).toBeInTheDocument()
        await act(async () => reload({ conversations: [], sections: [] }))
        expect(screen.getByText('fresh')).toBeInTheDocument()
    })

    it('keeps the menu to its items: the texts are presentational and describe the item they explain', async () => {
        renderSidebar(fakeServer([excerpt('e1', 'Report: Tokyo')]))
        await arm()
        const box = await tickbox()

        const roles = [...screen.getByRole('menu').children].map((child) => child.getAttribute('role'))
        expect(roles.every((role) => role === 'menuitem' || role === 'menuitemcheckbox' || role === 'none')).toBe(true)
        expect(document.getElementById(box.getAttribute('aria-describedby') ?? '')).toHaveTextContent('Report: Tokyo')
    })

    it('puts the checkbox before the confirm button, and Escape cancels the whole delete', async () => {
        const client = fakeServer([excerpt('e1')])
        renderSidebar(client)
        await arm()
        const box = await tickbox()
        const confirmButton = screen.getByRole('menuitem', { name: /confirm deleting mine/i })

        expect(box.compareDocumentPosition(confirmButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
        fireEvent.click(box)
        fireEvent.keyDown(box, { key: 'Escape' })
        expect(screen.queryByRole('menu')).toBeNull()
        expect(client.delete).not.toHaveBeenCalled()

        await arm()
        expect(await tickbox()).toHaveAttribute('aria-checked', 'false')
    })

    it('asks for a row of a server section too; an excerpt has no dependents and keeps the plain confirmation', async () => {
        const client = fakeServer([excerpt('e1', 'Report: Tokyo')])
        renderSidebar(client)
        await arm('Report: Tokyo')

        await waitFor(() => expect(screen.queryByText(/checking for related conversations/i)).toBeNull())
        expect(client.dependentsListing).toHaveBeenCalledWith('e1')
        expect(screen.queryByRole('menuitemcheckbox')).toBeNull()
        expect(screen.getByText('Reviewers lose access.')).toBeInTheDocument()
    })

    it('asks about an owned source that an extension moved into a section', async () => {
        const client = fakeServer([excerpt('e1')])
        const owned = await client.listWithSections()
        client.listWithSections = async () => ({
            conversations: [],
            sections: [{ ...owned.sections[0], id: 'projects', title: 'Projects', deleteHint: null, conversations: owned.conversations }],
        })
        renderSidebar(client)
        await arm()

        expect(await tickbox()).toHaveAttribute('aria-checked', 'false')
    })

    it('words the question as the app says when it passes its own copy', async () => {
        const describeDependents = vi.fn(() => ({ question: 'Remove the shared copy', ifKept: 'They can still read it.', ifDeleted: 'Gone for them.' }))
        renderSidebar(fakeServer([excerpt('e1')]), { describeDependents })
        await arm()

        expect(await screen.findByRole('menuitemcheckbox', { name: 'Remove the shared copy' })).toBeInTheDocument()
        expect(describeDependents).toHaveBeenCalledWith([expect.objectContaining({ conversation_id: 'e1' })])
        expect(screen.getByText('They can still read it.')).toBeInTheDocument()
    })

    it('words an unknown kind generically', async () => {
        const client = fakeServer([], {
            dependentsListing: vi.fn(async () => ({ dependents: [{ conversation_id: 'x', kind: 'whatever', title: null }], fingerprint: 'fp' })),
        })
        renderSidebar(client)
        await arm()

        expect(await screen.findByRole('menuitemcheckbox', { name: /also delete the related conversation$/i })).toBeInTheDocument()
        expect(screen.getByRole('menu')).toHaveTextContent('x')
    })

    it('words a kind named like an Object member generically', () => {
        for (const kind of ['constructor', 'toString', '__proto__']) {
            expect(defaultDependentsCopy([{ conversation_id: 'x', kind, title: null }]).question).toBe('Also delete the related conversation')
        }
    })
})

describe('delete with dependents, through the real HistoryClient', () => {
    it('asks GET /api/conversations/dependents, then sends dependents=true with its fingerprint and no id', async () => {
        const state = { owned: [{ conversation_id: 'c1', title: 'Mine', owned: true }], excerpts: [{ conversation_id: 'x1', title: 'Excerpt', owned: true }] }
        const calls: string[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                calls.push(`${init?.method ?? 'GET'} ${url}`)
                if (init?.method === 'DELETE') {
                    state.owned = []
                    state.excerpts = []
                    return new Response(null, { status: 204 })
                }
                if (url.includes('/dependents')) {
                    return new Response(JSON.stringify({ dependents: [{ conversation_id: 'x1', kind: 'report_excerpt', title: 'Excerpt' }], fingerprint: 'f1' }), { status: 200 })
                }
                return new Response(
                    JSON.stringify({ conversations: state.owned, sections: [{ id: 'reports', title: 'Reports', conversations: state.excerpts }] }),
                    { status: 200 }
                )
            })
        )
        try {
            renderSidebar(new HistoryClient({ baseUrl: 'http://x' }))
            await arm('Mine')
            fireEvent.click(await tickbox())
            await confirm('Mine')

            await waitFor(() => expect(screen.queryByText('Excerpt', { selector: '.agui-sidebar-item-title' })).toBeNull())
            expect(calls).toContain('GET http://x/api/conversations/dependents?conversation_id=c1')
            expect(calls).toContain('DELETE http://x/api/conversations?conversation_id=c1&dependents=true&fingerprint=f1')
            expect(calls.filter((call) => call.startsWith('DELETE'))).toHaveLength(1)
        } finally {
            vi.unstubAllGlobals()
        }
    })

    it('shows the refusal message for a 409', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                if (init?.method === 'DELETE') return new Response(null, { status: 409 })
                if (url.includes('/dependents')) {
                    return new Response(JSON.stringify({ dependents: [{ conversation_id: 'x1', kind: 'report_excerpt', title: 'E' }], fingerprint: 'f1' }), { status: 200 })
                }
                return new Response(JSON.stringify({ conversations: [{ conversation_id: 'c1', title: 'Mine', owned: true }] }), { status: 200 })
            })
        )
        try {
            renderSidebar(new HistoryClient({ baseUrl: 'http://x' }))
            await arm('Mine')
            fireEvent.click(await tickbox())
            await confirm('Mine')

            expect(await screen.findByText(/nothing was deleted/i)).toBeInTheDocument()
            expect(screen.getByText('Mine')).toBeInTheDocument()
        } finally {
            vi.unstubAllGlobals()
        }
    })
})
