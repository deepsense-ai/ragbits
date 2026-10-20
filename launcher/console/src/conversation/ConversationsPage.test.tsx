import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConversationsPage } from './ConversationsPage'
import { EMPTY_RANGE } from '../console/timeRange'
import {
    ownerHint,
    ownerLabel,
    type ConversationRow,
    contentLabel,
    conversationsEndpoint,
    initialProject,
    orderedPage,
    pageSummary,
} from './listState'

function row(over: Partial<ConversationRow> = {}): ConversationRow {
    return {
        conversation_id: 'c1',
        tenant_id: 'acme.example',
        title: 'spend last week',
        sdk: 'claude',
        channel: 'web',
        status: 'active',
        user_id: 'ada',
        created_at: '2026-08-20T12:00:00Z',
        updated_at: '2026-08-24T12:00:00Z',
        content: 'unknown',
        ...over,
    }
}

/** One fetch stub for both routes the page calls, keyed on the URL. */
function serving(projects: unknown, conversations: unknown) {
    return vi.fn((url: string) =>
        Promise.resolve({
            ok: true,
            json: async () => (url.includes('/console/projects') ? projects : conversations),
            text: async () => '',
        })
    )
}

afterEach(() => {
    // Unmount before the environment goes: a page with a second fetch in flight would
    // otherwise settle into a torn-down DOM.
    cleanup()
    vi.unstubAllGlobals()
})

describe('what the index may claim', () => {
    /** Content leaves a conversation only in recorded ways — a purge marks the row, an erasure
     *  removes it — so "no mark" is a state worth naming rather than a blank cell. */
    it('names the readable state instead of leaving it blank', () => {
        expect(contentLabel('readable')).toBe('readable')
        expect(contentLabel('purged')).toBe('messages removed')
    })

    /** A state added server-side later is shown as itself rather than dropped. */
    it('passes an unfamiliar state through', () => {
        expect(contentLabel('encrypted')).toBe('encrypted')
    })
})

describe('asking the launcher for a page', () => {
    const url = (search: string, offset: number) =>
        conversationsEndpoint('billing', { ...EMPTY_RANGE, from: '2026-08-20' }, search, offset)

    /** Every filter goes to the launcher, because only the launcher can see past this page. A
     *  filter applied to the answer could only hide rows already sent. */
    it('sends the filters and the page to the launcher', () => {
        const query = new URLSearchParams(url('tokyo', 100).split('?')[1])

        expect(query.get('search')).toBe('tokyo')
        expect(query.get('from')).toBe('2026-08-20')
        expect(query.get('offset')).toBe('100')
        expect(query.get('limit')).toBe('50')
        expect(query.get('tz')).not.toBeNull()
    })

    /** An empty box is not a filter for the empty string. */
    it('leaves a blank search out of the request', () => {
        expect(new URLSearchParams(url('   ', 0).split('?')[1]).has('search')).toBe(false)
    })

    /** The footer counts the whole filtered set, so page four can say there is a page five. */
    it('describes the window over the whole result', () => {
        const listing = { conversations: [row(), row()], total: 1284, offset: 100, limit: 50 }

        expect(pageSummary(listing)).toBe('101–102 of 1,284')
        expect(pageSummary({ conversations: [], total: 0, offset: 0, limit: 50 })).toBe('')
    })
})

describe('ordering the page', () => {
    const rows = [
        row({ conversation_id: 'newer', updated_at: '2026-08-24T10:00:00Z' }),
        row({ conversation_id: 'older', updated_at: '2026-08-20T10:00:00Z' }),
    ]

    /** The launcher sorted the whole set; `oldest` reverses this page rather than re-sorting it,
     *  so the two directions cannot disagree about ties. */
    it('reverses what the launcher sent rather than sorting again', () => {
        expect(orderedPage(rows, 'newest').map((r: ConversationRow) => r.conversation_id)).toEqual([
            'newer',
            'older',
        ])
        expect(orderedPage(rows, 'oldest').map((r: ConversationRow) => r.conversation_id)).toEqual([
            'older',
            'newer',
        ])
    })
})

describe('which project the index opens on', () => {
    const projects = [
        { name: 'billing', registered: true },
        { name: 'support', registered: false },
    ]

    it('returns to the one last looked at', () => {
        expect(initialProject(projects, 'support')).toBe('support')
    })

    /** A remembered project the record no longer holds must not leave the page on a dead choice. */
    it('falls back to the first when the remembered one is gone', () => {
        expect(initialProject(projects, 'deleted-since')).toBe('billing')
    })
})

describe('the page', () => {
    it('lists a project’s conversations', async () => {
        vi.stubGlobal(
            'fetch',
            serving({ projects: [{ name: 'billing', registered: true }] }, {
                conversations: [row({ title: 'flights to Tokyo' })],
                total: 1,
                offset: 0,
                limit: 50,
            })
        )

        render(<ConversationsPage openConversation={() => {}} />)

        expect(await screen.findByText('flights to Tokyo')).toBeInTheDocument()
    })

    /** Where a conversation was started is a column, read off the row the launcher already lists
     *  (the first turn's channel); a row older than the field shows a dash, not a guess. */
    it('shows the channel a conversation was started in', async () => {
        vi.stubGlobal(
            'fetch',
            serving({ projects: [{ name: 'billing', registered: true }] }, {
                conversations: [
                    row({ conversation_id: 'c1', title: 'asked from Slack', channel: 'slack' }),
                    row({ conversation_id: 'c2', title: 'older than the field', channel: null }),
                ],
                total: 2,
                offset: 0,
                limit: 50,
            })
        )

        render(<ConversationsPage openConversation={() => {}} />)

        expect(await screen.findByText('asked from Slack')).toBeInTheDocument()
        expect(screen.getByRole('columnheader', { name: 'Channel' })).toBeInTheDocument()
        const cells = (label: string) =>
            Array.from(screen.getByText(label).closest('tr')?.querySelectorAll('td') ?? []).map(
                (cell) => cell.textContent
            )
        expect(cells('asked from Slack')).toContain('slack')
        expect(cells('older than the field')).toContain('—')
    })

    /** The record outlives the registration, and an operator looking for a deleted project's
     *  conversations should be told that is what they are looking at. */
    it('says when a project is no longer registered', async () => {
        vi.stubGlobal(
            'fetch',
            serving({ projects: [{ name: 'retired', registered: false }] }, {
                conversations: [row()],
                total: 1,
                offset: 0,
                limit: 50,
            })
        )

        render(<ConversationsPage openConversation={() => {}} />)

        await waitFor(() => {
            expect(screen.getByText(/removed from the launcher/)).toBeInTheDocument()
        })
    })

    /** A page is a window, and the footer is what tells the operator where the window sits — and
     *  that there is more behind it than the rows on screen. */
    it('says where in the whole result this page sits', async () => {
        vi.stubGlobal(
            'fetch',
            serving({ projects: [{ name: 'billing', registered: true }] }, {
                conversations: [row()],
                total: 1284,
                offset: 0,
                limit: 50,
            })
        )

        render(<ConversationsPage openConversation={() => {}} />)

        await waitFor(() => {
            expect(screen.getByText('1–1 of 1,284')).toBeInTheDocument()
        })
        expect(screen.getByRole('button', { name: /older/ })).toBeEnabled()
        expect(screen.getByRole('button', { name: /newer/ })).toBeDisabled()
    })
})

describe('naming a conversation\'s owner', () => {
    /** An account id is opaque by construction (ADR 0071): `acct_2113d6…` under a column headed
     *  "Owner" is the one thing about that person nobody can recognise. */
    it('prefers the name, then the address, then the id it always carried', () => {
        expect(ownerLabel(row({ user_id: 'acct_1', user_name: 'Ada Lovelace', user_email: 'ada@corp' }))).toBe(
            'Ada Lovelace',
        )
        expect(ownerLabel(row({ user_id: 'acct_1', user_name: null, user_email: 'ada@corp' }))).toBe('ada@corp')
        expect(ownerLabel(row({ user_id: 'acct_1', user_name: null, user_email: null }))).toBe('acct_1')
    })

    /** Absent fields are the state of an operator who may not read the directory, and of an id the
     *  directory has no row for. Both keep the id — honest, not a placeholder. */
    it('falls back to the id when nothing was resolved', () => {
        expect(ownerLabel(row({ user_id: 'acct_1' }))).toBe('acct_1')
        expect(ownerLabel(row({ user_id: null }))).toBe('—')
    })

    it('shows the address under the name, and never twice', () => {
        expect(ownerHint(row({ user_id: 'a', user_name: 'Ada', user_email: 'ada@corp' }))).toBe('ada@corp')
        // The address *is* the label here, so repeating it under itself would be noise.
        expect(ownerHint(row({ user_id: 'a', user_name: null, user_email: 'ada@corp' }))).toBe('')
    })
})
