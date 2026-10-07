import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { HistoryClient } from '@ragbits/agui'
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
        expect(parseSharesConfig({})).toEqual({ orgLinks: true, userSuggest: false, allowReplyGrants: false })
        expect(parseSharesConfig({ org_links: false, user_suggest: true })).toEqual({
            orgLinks: false,
            userSuggest: true,
            allowReplyGrants: false,
        })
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
            'http://api/api/users/suggest?q=bo',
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
    it('invites the typed address at the chosen permission and reports a pending share', async () => {
        const client = fakeClient()
        render(
            <ShareDialog client={client} conversationId="c1" conversationTitle="Trip" onClose={vi.fn()} allowReplyGrants />
        )
        expect(screen.getByRole('dialog')).toHaveAccessibleName(/Share “Trip”/)

        fireEvent.change(screen.getByLabelText('Invite by email'), { target: { value: 'bob@acme.com' } })
        fireEvent.change(screen.getByLabelText('Permission for the invite'), { target: { value: 'write' } })
        fireEvent.click(screen.getByRole('button', { name: 'Invite' }))

        await waitFor(() => expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'write'))
        expect(await screen.findByRole('status')).toHaveTextContent(/hasn’t signed in yet/)
    })

    it('offers no "Can reply" when reply grants are off and invites view-only', async () => {
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({
                shares: [{ granteeUserId: 'bob', name: 'Bob', email: 'bob@acme.com', permission: 'read', createdAt: '' }],
                pending: [],
                link: { token: 'tok', permission: 'read', createdAt: '' },
            }),
        })
        render(<ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />)
        await screen.findByRole('button', { name: 'Revoke access for Bob' })
        expect(screen.queryByText('Can reply')).toBeNull()
        expect(screen.queryByRole('combobox')).toBeNull()
        expect(screen.getAllByText('Can view')).toHaveLength(3) // invite, link, grantee

        fireEvent.change(screen.getByLabelText('Invite by email'), { target: { value: 'bob@acme.com' } })
        fireEvent.click(screen.getByRole('button', { name: 'Invite' }))
        await waitFor(() => expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'read'))
    })

    it('offers "Can reply" in every permission select when reply grants are on', async () => {
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({
                shares: [{ granteeUserId: 'bob', name: 'Bob', email: 'bob@acme.com', permission: 'read', createdAt: '' }],
                pending: [],
                link: { token: 'tok', permission: 'read', createdAt: '' },
            }),
        })
        render(
            <ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} allowReplyGrants />
        )
        await screen.findByRole('button', { name: 'Revoke access for Bob' })
        for (const label of ['Permission for the invite', 'Permission for the link', 'Permission for Bob']) {
            expect(within(screen.getByLabelText(label)).getByRole('option', { name: 'Can reply' })).toBeInTheDocument()
        }
    })

    it('offers a plain email field without a suggester and a picker with one', async () => {
        const client = fakeClient()
        const { unmount } = render(
            <ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />
        )
        expect(screen.getByLabelText('Invite by email')).not.toHaveAttribute('role', 'combobox')
        unmount()

        mockSuggest([{ email: 'bob@acme.com', name: 'Bob' }, { email: 'bobby@acme.com' }])
        render(
            <ShareDialog
                client={client}
                conversationId="c1"
                conversationTitle={null}
                onClose={vi.fn()}
                suggestApi={{ apiUrl: 'http://api' }}
            />
        )
        const input = screen.getByRole('combobox', { name: 'Invite by email' })
        fireEvent.change(input, { target: { value: 'bo' } })
        const listbox = await screen.findByRole('listbox', { name: 'Suggested people' })
        const options = within(listbox).getAllByRole('option')
        expect(options.map((o) => o.textContent)).toEqual(['Bobbob@acme.com', 'bobby@acme.com'])

        // Arrow down + Enter picks the first suggestion and fills the field — it does not invite.
        fireEvent.keyDown(input, { key: 'ArrowDown' })
        fireEvent.keyDown(input, { key: 'Enter' })
        expect(input).toHaveValue('bob@acme.com')
        expect(client.invite).not.toHaveBeenCalled()
        expect(screen.queryByRole('listbox')).toBeNull()
    })

    it('hides the org link controls when the application disabled them', async () => {
        const client = fakeClient()
        render(
            <ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} orgLinks={false} />
        )
        await waitFor(() => expect(client.listShares).toHaveBeenCalled())
        expect(screen.queryByRole('button', { name: /Create link/ })).toBeNull()
    })

    it('lists current grantees and revokes one', async () => {
        const client = fakeClient({
            listShares: vi.fn().mockResolvedValue({
                shares: [{ granteeUserId: 'bob', name: 'Bob', email: 'bob@acme.com', permission: 'read', createdAt: '' }],
                pending: [{ email: 'carol@acme.com', permission: 'write', createdAt: '' }],
                link: null,
            }),
        })
        render(<ShareDialog client={client} conversationId="c1" conversationTitle={null} onClose={vi.fn()} />)
        fireEvent.click(await screen.findByRole('button', { name: 'Revoke access for Bob' }))
        await waitFor(() => expect(client.revokeShare).toHaveBeenCalledWith('c1', 'bob'))
        fireEvent.click(screen.getByRole('button', { name: 'Cancel the invite for carol@acme.com' }))
        await waitFor(() => expect(client.cancelPendingShare).toHaveBeenCalledWith('c1', 'carol@acme.com'))
    })

    it('closes on Escape', () => {
        const onClose = vi.fn()
        render(<ShareDialog client={fakeClient()} conversationId="c1" conversationTitle={null} onClose={onClose} />)
        fireEvent.keyDown(document, { key: 'Escape' })
        expect(onClose).toHaveBeenCalled()
    })
})
