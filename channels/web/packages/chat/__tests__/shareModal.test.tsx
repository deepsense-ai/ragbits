import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ConversationShares, HistoryClient } from '@ragbits/agui'
import { ShareModal } from '../src/components/ShareModal'

afterEach(cleanup)

const EMPTY: ConversationShares = { shares: [], pending: [], link: null }

/** A HistoryClient stub with just the sharing surface the modal touches. */
function stubClient(overrides: Partial<HistoryClient> = {}): HistoryClient {
    return {
        listShares: vi.fn().mockResolvedValue(EMPTY),
        invite: vi
            .fn()
            .mockResolvedValue({ status: 'granted', granteeUserId: 'bob', permission: 'read' }),
        createShareLink: vi.fn().mockResolvedValue({ token: 'tok-1', permission: 'read' }),
        setSharePermission: vi.fn(),
        revokeShare: vi.fn(),
        cancelPendingShare: vi.fn(),
        revokeShareLink: vi.fn(),
        ...overrides,
    } as unknown as HistoryClient
}

function open(client: HistoryClient, allowReplyGrants = false) {
    render(
        <ShareModal
            client={client}
            conversationId="c1"
            conversationTitle="A chat"
            allowReplyGrants={allowReplyGrants}
            onClose={vi.fn()}
        />
    )
    return client
}

const emailBox = () => screen.getByLabelText('Invite by email')
const inviteButton = () => screen.getByRole('button', { name: 'Invite' })
const invitePermission = () => screen.getByLabelText('Permission for the invite')

describe('ShareModal email validation', () => {
    it('disables Invite until the address looks like an email', async () => {
        open(stubClient())
        await waitFor(() => expect(inviteButton()).toBeDisabled()) // empty

        fireEvent.change(emailBox(), { target: { value: 'not-an-email' } })
        expect(inviteButton()).toBeDisabled()

        fireEvent.change(emailBox(), { target: { value: 'bob@acme.com' } })
        expect(inviteButton()).toBeEnabled()
    })

    it('refuses to send a malformed address and never calls the client', async () => {
        const client = open(stubClient())
        // Enter bypasses the disabled button, so the in-handler guard is what must catch it.
        fireEvent.change(emailBox(), { target: { value: 'nope' } })
        fireEvent.keyDown(emailBox(), { key: 'Enter' })

        expect(await screen.findByRole('alert')).toHaveTextContent(/email address/i)
        expect(client.invite).not.toHaveBeenCalled()
    })

    it('sends a well-formed invite at the chosen permission', async () => {
        const client = open(stubClient(), true)
        fireEvent.change(emailBox(), { target: { value: 'bob@acme.com' } })
        fireEvent.change(invitePermission(), { target: { value: 'write' } })
        fireEvent.click(inviteButton())

        await waitFor(() =>
            expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'write')
        )
    })

    it('defaults an invite to read-only', async () => {
        const client = open(stubClient())
        fireEvent.change(emailBox(), { target: { value: 'bob@acme.com' } })
        fireEvent.click(inviteButton())

        await waitFor(() =>
            expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'read')
        )
    })
})

describe('ShareModal invites hand back nothing to relay (ADR 0017)', () => {
    it('tells the owner an unregistered invitee will see it after signing in — with no link', async () => {
        const client = open(
            stubClient({
                invite: vi
                    .fn()
                    .mockResolvedValue({
                        status: 'pending',
                        email: 'new@acme.com',
                        permission: 'read',
                    }),
            })
        )
        fireEvent.change(emailBox(), { target: { value: 'new@acme.com' } })
        fireEvent.click(inviteButton())

        expect(await screen.findByRole('status')).toHaveTextContent(
            /hasn’t signed in yet/i
        )
        // The whole point of the reshape: nothing token-shaped is ever surfaced for the owner to send.
        expect(screen.queryByLabelText('Invite link')).toBeNull()
        expect(client.createShareLink).not.toHaveBeenCalled()
    })

    it('confirms an immediate grant for someone who already has an account', async () => {
        open(stubClient())
        fireEvent.change(emailBox(), { target: { value: 'bob@acme.com' } })
        fireEvent.click(inviteButton())

        expect(await screen.findByRole('status')).toHaveTextContent(/now has access/i)
    })
})

describe('ShareModal org link', () => {
    it('creates a link when none exists, then shows its URL', async () => {
        const listShares = vi
            .fn()
            .mockResolvedValueOnce(EMPTY)
            .mockResolvedValue({
                shares: [],
                pending: [],
                link: { token: 'tok-1', permission: 'read' },
            } satisfies ConversationShares)
        const client = open(stubClient({ listShares }))

        fireEvent.click(await screen.findByRole('button', { name: 'Create link' }))

        await waitFor(() => expect(client.createShareLink).toHaveBeenCalledWith('c1', 'read'))
        const url = (await screen.findByLabelText('Shareable link')) as HTMLInputElement
        expect(url.value).toContain('?share=tok-1')
    })

    it('re-permissions the link in place, keeping the token a circulated URL points at', async () => {
        const client = open(
            stubClient({
                listShares: vi.fn().mockResolvedValue({
                    shares: [],
                    pending: [],
                    link: { token: 'tok-1', permission: 'read' },
                } satisfies ConversationShares),
            }),
            true
        )
        fireEvent.change(await screen.findByLabelText('Permission for the link'), {
            target: { value: 'write' },
        })

        await waitFor(() => expect(client.createShareLink).toHaveBeenCalledWith('c1', 'write'))
        // Nothing was revoked — the existing URL must keep working across a permission change.
        expect(client.revokeShareLink).not.toHaveBeenCalled()
    })

    it('revokes the link', async () => {
        const client = open(
            stubClient({
                listShares: vi.fn().mockResolvedValue({
                    shares: [],
                    pending: [],
                    link: { token: 'tok-1', permission: 'read' },
                } satisfies ConversationShares),
            })
        )
        fireEvent.click(
            await screen.findByRole('button', { name: 'Revoke the shareable link' })
        )
        await waitFor(() =>
            expect(client.revokeShareLink).toHaveBeenCalledWith('c1', 'tok-1')
        )
    })
})

describe('ShareModal access list', () => {
    const POPULATED: ConversationShares = {
        shares: [
            {
                granteeUserId: 'google_bob',
                name: 'Bob Chen',
                email: 'bob@acme.com',
                permission: 'read',
            },
        ],
        pending: [{ email: 'new@acme.com', permission: 'write' }],
        link: null,
    }

    it('lists grantees and pending invites, marking what each may do', async () => {
        open(stubClient({ listShares: vi.fn().mockResolvedValue(POPULATED) }), true)
        await screen.findByText(/Bob Chen/)
        expect(screen.getByLabelText('Permission for Bob Chen')).toHaveValue('read')
        expect(screen.getByText(/waiting for first sign-in/i)).toBeInTheDocument()
    })

    it('changes an existing grantee’s permission', async () => {
        const client = open(stubClient({ listShares: vi.fn().mockResolvedValue(POPULATED) }), true)
        fireEvent.change(await screen.findByLabelText('Permission for Bob Chen'), {
            target: { value: 'write' },
        })
        await waitFor(() =>
            expect(client.setSharePermission).toHaveBeenCalledWith('c1', 'google_bob', 'write')
        )
    })

    it('cancels a pending invite by address, not by token', async () => {
        const client = open(stubClient({ listShares: vi.fn().mockResolvedValue(POPULATED) }))
        fireEvent.click(
            await screen.findByRole('button', { name: 'Cancel the invite for new@acme.com' })
        )
        await waitFor(() =>
            expect(client.cancelPendingShare).toHaveBeenCalledWith('c1', 'new@acme.com')
        )
    })

    it('revokes a grantee', async () => {
        const client = open(stubClient({ listShares: vi.fn().mockResolvedValue(POPULATED) }))
        fireEvent.click(
            await screen.findByRole('button', { name: 'Revoke access for Bob Chen' })
        )
        await waitFor(() =>
            expect(client.revokeShare).toHaveBeenCalledWith('c1', 'google_bob')
        )
    })
})

it('hides organization links while retaining individual invitations when disabled', async () => {
    const client = stubClient({ listShares: vi.fn().mockResolvedValue({
        ...EMPTY, link: { token: 'old-link', permission: 'write' },
    }) })
    render(<ShareModal client={client} conversationId="c1" conversationTitle="Chat"
        orgLinks={false} onClose={vi.fn()} />)
    await waitFor(() => expect(client.listShares).toHaveBeenCalled())
    expect(screen.queryByLabelText('Shareable link')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Permission for the link')).not.toBeInTheDocument()
    fireEvent.change(emailBox(), { target: { value: 'bob@example.com' } })
    fireEvent.click(inviteButton())
    await waitFor(() => expect(client.invite).toHaveBeenCalled())
    expect(client.createShareLink).not.toHaveBeenCalled()
})

describe('ShareModal reply grants (features.shares.allow_reply_grants)', () => {
    const WITH_LINK_AND_GRANTEE: ConversationShares = {
        shares: [{ granteeUserId: 'google_bob', name: 'Bob Chen', email: 'bob@acme.com', permission: 'read' }],
        pending: [],
        link: { token: 'tok-1', permission: 'read' },
    }

    it('offers no "Can reply" anywhere when off, and still invites view-only', async () => {
        const client = open(stubClient({ listShares: vi.fn().mockResolvedValue(WITH_LINK_AND_GRANTEE) }))
        await screen.findByText(/Bob Chen/)
        expect(screen.queryByText('Can reply')).not.toBeInTheDocument()
        expect(screen.queryByRole('combobox')).not.toBeInTheDocument()
        expect(screen.getAllByText('Can view')).toHaveLength(3) // invite, link, grantee

        fireEvent.change(emailBox(), { target: { value: 'bob@acme.com' } })
        fireEvent.click(inviteButton())
        await waitFor(() => expect(client.invite).toHaveBeenCalledWith('c1', 'bob@acme.com', 'read'))
    })

    it('offers "Can reply" in every permission select when on', async () => {
        open(stubClient({ listShares: vi.fn().mockResolvedValue(WITH_LINK_AND_GRANTEE) }), true)
        await screen.findByText(/Bob Chen/)
        for (const label of ['Permission for the invite', 'Permission for the link', 'Permission for Bob Chen']) {
            expect(within(screen.getByLabelText(label)).getByRole('option', { name: 'Can reply' })).toBeInTheDocument()
        }
    })
})
