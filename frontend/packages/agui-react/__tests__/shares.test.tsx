import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ConversationSummary, HistoryClient } from '@ragbits/agui'
import { ConversationSidebar } from '@ragbits/agui-react'

afterEach(cleanup)

const OWNED: ConversationSummary = {
    conversationId: 'mine',
    title: 'My trip',
    sdk: 'stub',
    status: 'active',
    createdAt: null,
    updatedAt: null,
    owned: true,
    sharedBy: null,
    permission: 'write',
    unseen: false,
}

const SHARED: ConversationSummary = {
    conversationId: 'theirs',
    title: 'Alice’s plan',
    sdk: 'stub',
    status: 'active',
    createdAt: null,
    updatedAt: null,
    owned: false,
    sharedBy: 'alice',
    permission: 'read',
    unseen: false,
}

/** A share addressed to this person that they have never opened, and may reply in. */
const SHARED_UNSEEN_WRITABLE: ConversationSummary = {
    ...SHARED,
    conversationId: 'unseen',
    title: 'Cost model draft',
    sharedBy: 'bob',
    permission: 'write',
    unseen: true,
}

/** Reachable only because the org link is open — nobody addressed it to this person, so it must
 *  never badge, however new it is to them (@nb/adr/0022). */
const ORG_LINKED: ConversationSummary = {
    ...SHARED,
    conversationId: 'org',
    title: 'Team retro',
    sharedBy: 'carol',
    permission: 'read',
    unseen: false,
}

function fakeClient(rows: ConversationSummary[]): HistoryClient {
    return {
        list: async () => rows,
        delete: vi.fn(async () => undefined),
        rename: vi.fn(async (_id: string, title: string) => ({ title })),
    } as unknown as HistoryClient
}

describe('ConversationSidebar sharing split', () => {
    it('separates owned conversations from ones shared with you', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([OWNED, SHARED])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('My trip')
        // The shared one is listed under its own section, labelled with the owner.
        expect(screen.getByText('Alice’s plan')).toBeInTheDocument()
        expect(screen.getByText('shared with you')).toBeInTheDocument()
        expect(screen.getByText('shared by alice')).toBeInTheDocument()
    })

    it('offers the share button only on owned rows, and reports the id + title', async () => {
        const onShare = vi.fn()
        render(
            <ConversationSidebar
                client={fakeClient([OWNED, SHARED])}
                onSelect={() => {}}
                onShare={onShare}
            />
        )
        await screen.findByText('My trip')

        // Exactly one share button — the shared row gets none (it's read-only).
        const shareButtons = screen.getAllByRole('button', { name: /^Share / })
        expect(shareButtons).toHaveLength(1)
        fireEvent.click(shareButtons[0])
        expect(onShare).toHaveBeenCalledWith('mine', 'My trip')
    })

    it('never renders rename/delete/share on a shared row', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([SHARED])}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
                onShare={() => {}}
            />
        )
        await screen.findByText('Alice’s plan')
        expect(screen.queryByRole('button', { name: /rename/i })).toBeNull()
        expect(screen.queryByRole('button', { name: /delete/i })).toBeNull()
        expect(screen.queryByRole('button', { name: /^share /i })).toBeNull()
    })

    it('badges shares that have not been opened, and counts them on the section header', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([SHARED, SHARED_UNSEEN_WRITABLE, ORG_LINKED])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('Cost model draft')
        // One dot, on the one unopened row — not on the already-seen or org-linked ones.
        expect(screen.getAllByLabelText('new share')).toHaveLength(1)
        expect(screen.getByText('1')).toBeInTheDocument()
    })

    it('says on the row when a share lets you reply', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([SHARED, SHARED_UNSEEN_WRITABLE])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('Cost model draft')
        expect(screen.getByText('shared by bob \u00b7 you can reply')).toBeInTheDocument()
        // A read-only share says nothing extra — the absence is the signal.
        expect(screen.getByText('shared by alice')).toBeInTheDocument()
    })

    it('a shared row is still selectable', async () => {
        const onSelect = vi.fn()
        render(
            <ConversationSidebar
                client={fakeClient([SHARED])}
                onSelect={onSelect}
            />
        )
        await screen.findByText('Alice’s plan')
        fireEvent.click(screen.getByText('Alice’s plan'))
        expect(onSelect).toHaveBeenCalledWith('theirs')
    })
})
