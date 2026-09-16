import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConversationPage } from './ConversationPage'
import {
    conversationHref,
    conversationTarget,
    openableConversation,
    stateNotice,
} from './conversationState'

const TARGET = { agent: 'billing', tenantId: 'acme.example', conversationId: 'c1' }

function answer(payload: unknown, ok = true, text = '') {
    return vi.fn().mockResolvedValue({
        ok,
        json: async () => payload,
        text: async () => text,
    })
}

function replay(state: string, turns: unknown[] = []) {
    return {
        conversation_id: 'c1',
        tenant_id: 'acme.example',
        agent: 'billing',
        title: 'spend last week',
        sdk: 'claude',
        status: 'active',
        user_id: 'ada',
        created_at: '2026-08-20T12:00:00+00:00',
        updated_at: '2026-08-20T12:05:00+00:00',
        owned: false,
        permission: 'read',
        turns,
        content: { state },
        asset_base: '/ragbits/api/agents/billing/assets/dGVuYW50/YzE',
    }
}

afterEach(() => {
    // Unmount before the environment goes: a page with a second fetch in flight would
    // otherwise settle into a torn-down DOM.
    cleanup()
    vi.unstubAllGlobals()
})

describe('addressing a conversation', () => {
    /** An id may contain a slash (#236), which is exactly why it is not a path segment. */
    it('round-trips a target whose id would break a path', () => {
        const target = { ...TARGET, conversationId: 'tenant/acme/session-7' }

        expect(conversationTarget(new URL(conversationHref(target), 'https://x').search)).toEqual(
            target
        )
    })

    /** Two of the three parts is not an address: the page must not guess the third. */
    it('refuses a URL that names no tenant', () => {
        expect(conversationTarget('?agent=billing&id=c1')).toBeNull()
    })
})

describe('which rows are a way in', () => {
    const row = { tenant_id: 'acme.example', conversation_id: 'c1' }

    it('opens a row the launcher answered from its own copy', () => {
        expect(openableConversation('billing', row, 'host')).toEqual(TARGET)
    })

    /** A relayed answer proves the project is up, not that anything replicated here: the link would
     *  lead straight to the launcher's 503. */
    it('refuses a row that came from a relay', () => {
        expect(openableConversation('billing', row, undefined)).toBeNull()
    })

    /** A pivot grouping conversations aggregates the id column into a count, so the row carries a
     *  number and names no conversation. Linking it would open the id `7`. */
    it('refuses an aggregated row whose id is a count', () => {
        expect(
            openableConversation(
                'billing',
                { tenant_id: 'acme.example', conversation_id: 7 },
                'host'
            )
        ).toBeNull()
    })

    /** Cross-tenant record, so an id without a tenant is not an address. */
    it('refuses a row with no tenant', () => {
        expect(openableConversation('billing', { conversation_id: 'c1' }, 'host')).toBeNull()
    })
})

describe('what the page says when there is no transcript', () => {
    /** A state this console has never heard of — a marker added server-side, an encrypted
     *  conversation — must not render as an empty conversation. */
    it('reports an unknown state rather than showing nothing', () => {
        const notice = stateNotice('something-new')

        expect(notice.heading).toBe('Content unavailable')
        expect(notice.detail).toContain('something-new')
    })

    it('distinguishes a purge from an erasure', () => {
        expect(stateNotice('no-content').heading).toBe('No messages stored')
        expect(stateNotice('erased').heading).toBe('Erased')
        expect(stateNotice('purged').heading).toBe('Messages removed')
    })

    /** When and why, from the record — the operator should not have to open a runbook to learn
     *  that a policy did this rather than a person. */
    it('names when and under what policy the messages went', () => {
        const notice = stateNotice('purged', {
            removed_at: '2026-08-25T03:00:00Z',
            removal_reason: 'retention',
        })

        expect(notice.detail).toContain('by a retention policy')
        expect(notice.detail).toMatch(/2026/)
    })

    /** A marker written by something that did not name itself says less rather than something
     *  plausible: no date invented, no policy invented. */
    it('says only what the record knows', () => {
        const notice = stateNotice('purged', {})

        expect(notice.detail).not.toContain('by a retention policy')
        expect(notice.detail).toContain('were removed.')
    })
})

describe('the page', () => {
    it('renders the transcript the launcher answered with', async () => {
        vi.stubGlobal(
            'fetch',
            answer(
                replay('readable', [
                    {
                        turn_index: 0,
                        user: { message_id: 'u1', content: 'how much did we spend?' },
                        events: [
                            { type: 'TEXT_MESSAGE_START', messageId: 'm1', role: 'assistant' },
                            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: '$4.10' },
                            { type: 'TEXT_MESSAGE_END', messageId: 'm1' },
                        ],
                    },
                ])
            )
        )

        render(<ConversationPage target={TARGET} onBack={() => {}} backLabel="Analytics" />)

        expect(await screen.findByText('how much did we spend?')).toBeInTheDocument()
        expect(await screen.findByText('$4.10')).toBeInTheDocument()
    })

    /** The record's own answer, not an inference from an empty timeline: the page must never turn
     *  "we cannot show this" into "there is nothing here". */
    it('shows why a conversation is blank instead of an empty timeline', async () => {
        vi.stubGlobal('fetch', answer(replay('no-content')))

        render(<ConversationPage target={TARGET} onBack={() => {}} backLabel="Analytics" />)

        expect(await screen.findByText('No messages stored')).toBeInTheDocument()
    })

    /** A purge that took only the earlier turns. The survivors are real and are shown — under a
     *  line saying they are not the whole conversation, which alone they would look like. */
    it('shows the surviving turns of a partial conversation, and says they are partial', async () => {
        const payload = replay('partial', [
            { turn_index: 20, user: { message_id: 'u20', content: 'still there?' }, events: [] },
        ])
        payload.content = {
            state: 'partial',
            removed_at: '2026-08-25T03:00:00Z',
            removal_reason: 'retention',
        } as typeof payload.content
        vi.stubGlobal('fetch', answer(payload))

        render(<ConversationPage target={TARGET} onBack={() => {}} backLabel="Analytics" />)

        expect(await screen.findByText('Earlier messages removed')).toBeInTheDocument()
        expect(await screen.findByText('still there?')).toBeInTheDocument()
    })

    /** The second of the two screens the review asked for. Nothing emits `encrypted` yet — no
     *  conversation is encrypted anywhere — so this is the only thing that proves the screen works
     *  at all: metadata stays, the transcript does not appear, and the page says why. */
    it('renders the encrypted screen with what it can read and no transcript', async () => {
        const payload = replay('encrypted', [
            { turn_index: 0, user: { message_id: 'u1', content: 'should not be shown' }, events: [] },
        ])
        vi.stubGlobal('fetch', answer(payload))

        render(<ConversationPage target={TARGET} onBack={() => {}} backLabel="Conversations" />)

        expect(await screen.findByText('Encrypted')).toBeInTheDocument()
        // What we do have access to: the facts about the conversation.
        expect(screen.getByText('ada')).toBeInTheDocument()
        // What we do not: a word anybody said.
        expect(screen.queryByText('should not be shown')).not.toBeInTheDocument()
    })

    /** The launcher writes its refusals for an operator to read, so the operator gets to read them
     *  — "503" alone would send someone to the logs to learn the project's host is down. */
    it('shows the launcher’s own words when the read is refused', async () => {
        vi.stubGlobal(
            'fetch',
            answer(null, false, 'the project’s host is not answering, and its record is readable only through it')
        )

        render(<ConversationPage target={TARGET} onBack={() => {}} backLabel="Analytics" />)

        await waitFor(() => {
            expect(screen.getByText(/host is not answering/)).toBeInTheDocument()
        })
    })
})
