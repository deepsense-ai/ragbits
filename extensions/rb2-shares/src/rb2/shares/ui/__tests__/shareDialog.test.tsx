import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryApiError, type HistoryClient } from '@ragbits/agui'
import { parseSharesConfig, suggestUsers } from '../src/api'
import { ShareDialog } from '../src/ShareDialog'

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
})

function fakeClient(overrides: Partial<HistoryClient> = {}): HistoryClient {
    return {
        listShares: vi.fn().mockResolvedValue({ shares: [], pending: [], link: null }),
        invite: vi.fn().mockResolvedValue({ status: 'pending', email: 'bob@acme.com', permission: 'read', outsideOrg: false }),
        createShareLink: vi.fn(),
        revokeShareLink: vi.fn(),
        setSharePermission: vi.fn(),
        revokeShare: vi.fn(),
        cancelPendingShare: vi.fn(),
        ...overrides,
    } as unknown as HistoryClient
}

function mockSuggest(users: Array<{ email: string; name?: string | null; user_id?: string | null }>) {
    const fetchMock = vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ users }),
    })
    vi.stubGlobal('fetch', fetchMock)
    return fetchMock
}

describe('parseSharesConfig', () => {
    it('reads the capabilities and treats an absent feature as off', () => {
        expect(parseSharesConfig(undefined)).toBeNull()
        expect(parseSharesConfig({})).toEqual({
            orgLinks: true,
            userSuggest: false,
            allowReplyGrants: false,
            notifies: false,
            recipientNote: null,
            recipientDomains: null,
        })
        expect(
            parseSharesConfig({ org_links: false, user_suggest: true, notifies: true, recipient_note: 'They read.' })
        ).toEqual({
            orgLinks: false,
            userSuggest: true,
            allowReplyGrants: false,
            notifies: true,
            recipientNote: 'They read.',
            recipientDomains: null,
        })
    })

    it('reads the allowed recipient domains, and anything malformed as unrestricted', () => {
        expect(parseSharesConfig({ recipient_domains: ['Acme.com'] })?.recipientDomains).toEqual(['acme.com'])
        for (const value of [null, 'acme.com', [1], {}]) {
            expect(parseSharesConfig({ recipient_domains: value })?.recipientDomains).toBeNull()
        }
    })

    it('fails closed: only an explicit true turns reply grants on', () => {
        expect(parseSharesConfig({ allow_reply_grants: true })?.allowReplyGrants).toBe(true)
        for (const value of [false, 'true', 1, null]) {
            expect(parseSharesConfig({ allow_reply_grants: value })?.allowReplyGrants).toBe(false)
        }
    })
})

describe('suggestUsers', () => {
    it('asks the suggest route and normalises the rows', async () => {
        const fetchMock = mockSuggest([{ email: 'bob@acme.com', name: 'Bob', user_id: 'bob' }, { email: 'x@acme.com' }])
        const users = await suggestUsers({ apiUrl: 'http://api/' }, 'bo')
        expect(fetchMock).toHaveBeenCalledWith(
            'http://api/api/conversations/share-suggestions?q=bo',
            expect.objectContaining({ credentials: 'include' })
        )
        expect(users).toEqual([
            { email: 'bob@acme.com', name: 'Bob', userId: 'bob' },
            { email: 'x@acme.com', name: null, userId: null },
        ])
    })

    it('answers nothing on a failure and routes a 401 to the auth flow', async () => {
        const onAuthError = vi.fn()
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 401, json: async () => ({}) }))
        expect(await suggestUsers({ apiUrl: 'http://api', onAuthError }, 'x')).toEqual([])
        expect(onAuthError).toHaveBeenCalled()
    })
})

describe('ShareDialog', () => {
    const BOB = { granteeUserId: 'bob', name: 'Bob', email: 'bob@acme.com', permission: 'read' as const, openedAt: null }

    function addPerson(value: string) {
        const input = screen.getByLabelText('Add people')
        fireEvent.change(input, { target: { value } })
        fireEvent.keyDown(input, { key: 'Enter' })
    }

    it('names the conversation and shares with every person picked, at the chosen permission', async () => {
        const client = fakeClient()
        const onChanged = vi.fn()
        render(
            <ShareDialog
                client={client}
                conversationId="c1"
                conversationTitle="Trip"
                onClose={vi.fn()}
                onChanged={onChanged}
                allowReplyGrants
            />
        )
        expect(screen.getByRole('dialog')).toHaveAccessibleName('Share conversation')
        expect(screen.getByText('Trip')).toBeInTheDocument()

        addPerson('bob@acme.com')
        addPerson('carol@acme.com')
        expect(screen.getByRole('button', { name: 'Remove carol@acme.com' })).toBeInTheDocument()
        fireEvent.change(screen.getByLabelText('Permission for the people you add'), { target: { value: 'write' } })
        fireEvent.click(screen.getByRole('button', { name: 'Share' }))

        await waitFor(() => expect(client.invite).toHaveBeenCalledTimes(2))
        expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'write', { notify: undefined, note: undefined })
        expect(client.invite).toHaveBeenCalledWith('c1', 'carol@acme.com', 'write', { notify: undefined, note: undefined })
        expect(await screen.findByRole('status')).toHaveTextContent(/get access on first sign-in/)
        expect(onChanged).toHaveBeenCalled()
    })

    it('sends the note with the message, or skips the message when asked', async () => {
        const client = fakeClient()
        render(<ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} notifies />)
        addPerson('bob@acme.com')
        fireEvent.change(screen.getByLabelText('Note for the message'), { target: { value: 'Check the costs' } })
        fireEvent.click(screen.getByRole('button', { name: 'Share' }))
        await waitFor(() =>
            expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'read', {
                notify: true,
                note: 'Check the costs',
            })
        )

        addPerson('carol@acme.com')
        fireEvent.click(screen.getByLabelText('Send them a message with the link'))
        expect(screen.queryByLabelText('Note for the message')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Share' }))
        await waitFor(() =>
            expect(client.invite).toHaveBeenCalledWith('c1', 'carol@acme.com', 'read', { notify: false, note: undefined })
        )
    })

    it('offers no message options where the application tells nobody', () => {
        render(<ShareDialog client={fakeClient()} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />)
        expect(screen.queryByLabelText('Send them a message with the link')).toBeNull()
    })

    it('lists the owner first, then who has access and who is still invited', async () => {
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({
                owner: { userId: 'me', name: 'Szymon', email: 'szymon@acme.com' },
                shares: [{ ...BOB, openedAt: new Date().toISOString() }],
                pending: [{ email: 'carol@acme.com', permission: 'read' }],
                link: null,
            }),
        })
        render(
            <ShareDialog
                client={client}
                conversationId="c1"
                conversationTitle={null}
                onClose={vi.fn()}
                orgLinks={false}
                recipientNote="They read, never reply."
            />
        )
        const rows = within(await screen.findByRole('list')).getAllByRole('listitem')
        expect(rows.map((row) => row.textContent)).toEqual([
            expect.stringContaining('Owner'),
            expect.stringContaining('opened today'),
            expect.stringContaining('Invited'),
        ])
        expect(screen.getByText('They read, never reply.')).toBeInTheDocument()
        expect(screen.queryByRole('combobox')).toBeNull()
    })

    it('offers "Can reply" in every permission select when reply grants are on', async () => {
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({
                shares: [BOB],
                pending: [],
                link: { token: 'tok', permission: 'read' },
            }),
        })
        render(
            <ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} allowReplyGrants />
        )
        await screen.findByRole('button', { name: 'Options for Bob' })
        for (const label of ['Permission for the people you add', 'Permission for the link', 'Permission for Bob']) {
            expect(within(screen.getByLabelText(label)).getByRole('option', { name: 'Can reply' })).toBeInTheDocument()
        }
    })

    it('suggests people by name, picks without sharing, and marks who already has access', async () => {
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({ shares: [BOB], pending: [], link: null }),
        })
        mockSuggest([{ email: 'bob@acme.com', name: 'Bob' }, { email: 'bobby@acme.com', name: 'Bobby' }])
        render(
            <ShareDialog
                client={client}
                conversationId="c1"
                conversationTitle={null}
                onClose={vi.fn()}
                suggestApi={{ apiUrl: 'http://api' }}
            />
        )
        await screen.findByRole('button', { name: 'Options for Bob' })
        const input = screen.getByRole('combobox', { name: 'Add people' })
        fireEvent.change(input, { target: { value: 'bo' } })
        const listbox = await screen.findByRole('listbox', { name: 'Suggested people' })
        const [bob, bobby] = within(listbox).getAllByRole('option')
        expect(bob).toHaveAttribute('aria-disabled', 'true')
        expect(bob).toHaveTextContent('Has access')

        fireEvent.mouseDown(bobby)
        expect(screen.getByRole('button', { name: 'Remove Bobby' })).toBeInTheDocument()
        expect(input).toHaveValue('')
        expect(client.invite).not.toHaveBeenCalled()
    })

    it('holds a removal for Undo, so undoing leaves the grant untouched', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true })
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({
                shares: [BOB],
                pending: [{ email: 'carol@acme.com', permission: 'read' }],
                link: null,
            }),
        })
        render(<ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />)
        fireEvent.click(await screen.findByRole('button', { name: 'Options for Bob' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Remove access' }))
        expect(screen.queryByRole('button', { name: 'Options for Bob' })).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Undo' }))
        expect(screen.getByRole('button', { name: 'Options for Bob' })).toBeInTheDocument()
        await vi.advanceTimersByTimeAsync(10_000)
        expect(client.revokeShare).not.toHaveBeenCalled()
        expect(client.invite).not.toHaveBeenCalled()

        fireEvent.click(screen.getByRole('button', { name: 'Options for carol@acme.com' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Cancel invite' }))
        await vi.advanceTimersByTimeAsync(10_000)
        await waitFor(() => expect(client.cancelPendingShare).toHaveBeenCalledWith('c1', 'carol@acme.com'))
        vi.useRealTimers()
    })

    it('carries out a removal still waiting for Undo when the dialog closes', async () => {
        const client = fakeClient({ listShares: vi.fn().mockResolvedValue({ shares: [BOB], pending: [], link: null }) })
        const { unmount } = render(
            <ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />
        )
        fireEvent.click(await screen.findByRole('button', { name: 'Options for Bob' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Remove access' }))
        unmount()
        await waitFor(() => expect(client.revokeShare).toHaveBeenCalledWith('c1', 'bob'))
    })

    it('refuses an address outside the allowed domains before sharing', () => {
        const client = fakeClient()
        render(
            <ShareDialog
                client={client}
                conversationId="c1"
                conversationTitle={null}
                onClose={vi.fn()}
                recipientDomains={['acme.com']}
            />
        )
        fireEvent.change(screen.getByLabelText('Add people'), { target: { value: 'eve@other.org,' } })
        expect(screen.getByRole('alert')).toHaveTextContent('acme.com')
        addPerson('eve@other.org')
        expect(screen.queryByRole('button', { name: 'Remove eve@other.org' })).toBeNull()
        expect(screen.getByRole('alert')).toHaveTextContent('acme.com')
        expect(screen.getByRole('button', { name: 'Share' })).toBeDisabled()
        addPerson('bob@acme.com')
        expect(screen.queryByRole('alert')).toBeNull()
        expect(screen.getByRole('button', { name: 'Remove bob@acme.com' })).toBeInTheDocument()
    })

    it('keeps a failed invite in view after the list reloads', async () => {
        const client = fakeClient({ invite: vi.fn().mockRejectedValue(new HistoryApiError(422, 'Not allowed here')) })
        render(<ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />)
        addPerson('eve@other.org')
        fireEvent.click(screen.getByRole('button', { name: 'Share' }))
        await waitFor(() => expect(client.listShares).toHaveBeenCalledTimes(2))
        expect(await screen.findByRole('alert')).toHaveTextContent('Not allowed here')
    })

    it('never re-invites someone who already has access', async () => {
        const client = fakeClient({ listShares: vi.fn().mockResolvedValue({ shares: [BOB], pending: [], link: null }) })
        render(<ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />)
        await screen.findByRole('button', { name: 'Options for Bob' })
        fireEvent.change(screen.getByLabelText('Add people'), { target: { value: 'BOB@acme.com' } })
        expect(screen.getByRole('button', { name: 'Share' })).toBeDisabled()
    })

    it('copies the conversation address only where the host gives one', async () => {
        const writeText = vi.fn().mockResolvedValue(undefined)
        vi.stubGlobal('navigator', { clipboard: { writeText } })
        const { unmount } = render(
            <ShareDialog client={fakeClient()} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />
        )
        expect(screen.queryByRole('button', { name: 'Copy link' })).toBeNull()
        unmount()

        render(
            <ShareDialog
                client={fakeClient()}
                conversationId="c1"
                conversationTitle={null}
                onClose={vi.fn()}
                orgLinks={false}
                conversationHref="https://app/conversation/c1"
            />
        )
        fireEvent.click(screen.getByRole('button', { name: 'Copy link' }))
        await waitFor(() => expect(writeText).toHaveBeenCalledWith('https://app/conversation/c1'))
    })

    it('hides the org link controls when the application disabled them', async () => {
        const client = fakeClient()
        render(
            <ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} orgLinks={false} />
        )
        await waitFor(() => expect(client.listShares).toHaveBeenCalled())
        expect(screen.queryByRole('button', { name: /Create link/ })).toBeNull()
    })

    it('closes on Escape and on Done', () => {
        const onClose = vi.fn()
        render(<ShareDialog client={fakeClient()} conversationId="c1" conversationTitle={null} onClose={onClose} />)
        fireEvent.keyDown(document, { key: 'Escape' })
        fireEvent.click(screen.getByRole('button', { name: 'Done' }))
        expect(onClose).toHaveBeenCalledTimes(2)
    })
})
