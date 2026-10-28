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
    sharedWith: 0,
    orgLink: false,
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
    sharedWith: 0,
    orgLink: false,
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
 *  never badge, however new it is to them (ADR 0017). */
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
        listWithSections: async () => ({ conversations: rows, sections: [] }),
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
        // The shared one is listed under its own section.
        expect(screen.getByText('Alice’s plan')).toBeInTheDocument()
        expect(screen.getByText('shared with you')).toBeInTheDocument()
        // Who shared it is written on the row — the rail hides it visually to give the width to the
        // conversation's name, and the compact panel paints it, but it is in the DOM either way. A
        // tooltip is the wrong place for the only copy of something a reader needs: the panel is
        // rendered on touch devices, where there is no hover to reveal it with.
        expect(screen.getByText(/^shared by alice/)).toBeInTheDocument()
        // The row's accessible name carries it too, whichever way it is painted.
        expect(
            screen.getByRole('button', { name: /shared by alice/ })
        ).toBeInTheDocument()

        // And it is *also* one hover away, beside the row, for a reader in the narrow rail.
        expect(screen.queryByRole('tooltip')).toBeNull()
        fireEvent.mouseEnter(
            screen.getByRole('button', { name: /Alice’s plan/ })
        )
        expect(await screen.findByRole('tooltip')).toHaveTextContent(
            'shared by alice'
        )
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

        // Exactly one actions menu — the shared row gets none (it's read-only).
        const triggers = screen.getAllByRole('button', { name: /^Actions for / })
        expect(triggers).toHaveLength(1)

        fireEvent.click(triggers[0])
        fireEvent.click(screen.getByRole('menuitem', { name: 'Share My trip' }))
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
        // Not just the items — the row carries no trigger to reach them from.
        expect(screen.queryByRole('button', { name: /^Actions for / })).toBeNull()
        expect(screen.queryByRole('menuitem')).toBeNull()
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

    it('says on hover who shared a row and whether it lets you reply', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([SHARED, SHARED_UNSEEN_WRITABLE])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('Cost model draft')
        // The row's own control, which is what the tip is bound to.
        const rowOf = (name: string | RegExp) =>
            screen.getByRole('button', { name })

        fireEvent.mouseEnter(rowOf(/Cost model draft/))
        expect(await screen.findByRole('tooltip')).toHaveTextContent(
            'shared by bob \u00b7 you can reply'
        )
        fireEvent.mouseLeave(rowOf(/Cost model draft/))

        // A read-only share says nothing extra — the absence is the signal.
        fireEvent.mouseEnter(rowOf(/Alice’s plan/))
        const tip = await screen.findByRole('tooltip')
        expect(tip).toHaveTextContent('shared by alice')
        expect(tip).not.toHaveTextContent('you can reply')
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

describe('the owner sees which of their conversations are shared', () => {
    /** The owner's own row, held by two people and with no org link. */
    const SHARED_OUT: ConversationSummary = {
        ...OWNED,
        conversationId: 'out',
        title: 'Kyoto itinerary',
        sharedWith: 2,
    }

    it('marks a row that has left the owner\u2019s hands, and says who holds it on hover', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([OWNED, SHARED_OUT])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('Kyoto itinerary')

        // Exactly one mark: the private conversation carries none.
        const marks = screen.getAllByLabelText(/shared with/)
        expect(marks).toHaveLength(1)

        fireEvent.mouseEnter(
            screen.getByRole('button', { name: /Kyoto itinerary/ })
        )
        expect(await screen.findByRole('tooltip')).toHaveTextContent(
            'shared with 2 people'
        )
    })

    it('counts one grantee as a person, and names an open org link separately', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([
                    { ...SHARED_OUT, sharedWith: 1, orgLink: true },
                ])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('Kyoto itinerary')
        fireEvent.mouseEnter(
            screen.getByRole('button', { name: /Kyoto itinerary/ })
        )
        expect(await screen.findByRole('tooltip')).toHaveTextContent(
            'shared with 1 person \u00b7 link open to your organisation'
        )
    })

    it('marks a link-only conversation too — an open link is reach without a grantee', async () => {
        render(
            <ConversationSidebar
                client={fakeClient([{ ...OWNED, orgLink: true }])}
                onSelect={() => {}}
            />
        )
        await screen.findByText('My trip')
        expect(
            screen.getByLabelText('link open to your organisation')
        ).toBeInTheDocument()
    })
})
