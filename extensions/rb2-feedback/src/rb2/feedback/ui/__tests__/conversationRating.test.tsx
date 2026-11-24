/**
 * The conversation rating control (ADR 0287): offered to the owner once an assistant answered,
 * five stars plus an explicit zero and a separate clear, seeded from the replay, labelled for a
 * screen reader, and honest about a failed save.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ConversationReplay } from '@ragbits/agui'
import type { ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src/index'

afterEach(cleanup)
afterEach(() => vi.unstubAllGlobals())

const ENABLED = { like: { enabled: true }, dislike: { enabled: true }, categories: [], conversation_rating: { enabled: true, min: 0, max: 5 } }

function fakeStore(answered: boolean) {
    const state = {
        conversation: {
            threadId: 'c1',
            items: answered ? [{ kind: 'text', key: 'm1', messageId: 'm1', text: 'hi', streaming: false }] : [],
        },
    }
    return {
        getState: () => state,
        subscribe: () => () => {},
    } as unknown as ChatPluginUiContext['store']
}

function replay(conversationRating: ConversationReplay['conversationRating']): ConversationReplay {
    return { entries: [], feedback: new Map(), owned: true, permission: 'write', conversationRating }
}

let slot: HTMLElement

beforeEach(() => {
    slot = document.createElement('div')
    document.body.append(slot)
})

function ctxWith(overrides: Partial<ChatPluginUiContext> = {}, answered = true): ChatPluginUiContext {
    return {
        apiUrl: 'http://api.test',
        variant: 'full',
        store: fakeStore(answered),
        uiConfig: {} as ChatPluginUiContext['uiConfig'],
        scopes: null,
        featureConfig: ENABLED,
        readOnly: false,
        sharedWithMe: false,
        openedConversation: null,
        slots: { headerActions: null, headerCenter: null, sidebar: null, menu: null, composerAbove: slot, dock: null },
        setFeedback: () => {},
        setSelection: () => {},
        setMessageActions: () => {},
        renderers: undefined,
        setSlashCommands: () => {},
        onAuthError: () => {},
        shell: {} as ChatPluginUiContext['shell'],
        openConversation: async () => true,
        ...overrides,
    } as ChatPluginUiContext
}

function stubFetch(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
    const fn = vi.fn(async (url: string, init: RequestInit = {}) => handler(url, init))
    vi.stubGlobal('fetch', fn)
    return fn
}

const Ui = plugin.Ui!
const star = (value: number) => screen.getByTestId(`feedback-conversation-rating-${value}`)

describe('conversation rating', () => {
    it('is absent while the server has not enabled it', () => {
        render(<Ui ctx={ctxWith({ featureConfig: { ...ENABLED, conversation_rating: { enabled: false } } })} />)
        expect(screen.queryByTestId('feedback-conversation-rating')).toBeNull()
    })

    it('waits for an assistant response, and is never offered to a share recipient', () => {
        const { rerender } = render(<Ui ctx={ctxWith({}, false)} />)
        expect(screen.queryByTestId('feedback-conversation-rating')).toBeNull()
        rerender(<Ui ctx={ctxWith({ sharedWithMe: true })} />)
        expect(screen.queryByTestId('feedback-conversation-rating')).toBeNull()
        rerender(<Ui ctx={ctxWith()} />)
        expect(slot).toContainElement(screen.getByTestId('feedback-conversation-rating'))
    })

    it('labels six choices, zero distinct from unrated, and offers no clear until rated', () => {
        render(<Ui ctx={ctxWith()} />)
        const group = screen.getByRole('group', { name: 'How was this conversation?' })
        const choices = Array.from(group.querySelectorAll('button'))
        expect(choices.map((button) => button.getAttribute('aria-label'))).toEqual([
            '0 out of 5 — no stars',
            '1 out of 5 star',
            '2 out of 5 stars',
            '3 out of 5 stars',
            '4 out of 5 stars',
            '5 out of 5 stars',
        ])
        expect(choices.every((button) => button.getAttribute('aria-pressed') === 'false')).toBe(true)
        expect(screen.queryByTestId('feedback-conversation-rating-clear')).toBeNull()
    })

    it('restores the rating from the replay, including a zero', () => {
        const opened = { id: 'c1', replay: replay({ rating: 0, ratedAt: '2026-11-12T10:01:00+00:00' }) }
        render(<Ui ctx={ctxWith({ openedConversation: opened })} />)
        expect(star(0)).toHaveAttribute('aria-pressed', 'true')
        expect(star(1)).toHaveAttribute('aria-pressed', 'false')
        expect(screen.getByTestId('feedback-conversation-rating-clear')).toBeInTheDocument()
    })

    it('saves a rating, changes it, and clears it through the contract routes', async () => {
        const fetchMock = stubFetch((url, init) => {
            if (init.method === 'DELETE') {
                return new Response(JSON.stringify({ conversation_id: 'c1', rating: null, rated_at: null }), { status: 200 })
            }
            const { rating } = JSON.parse(String(init.body)) as { rating: number }
            return new Response(JSON.stringify({ conversation_id: 'c1', rating, rated_at: '2026-11-12T10:02:00+00:00' }), { status: 200 })
        })
        render(<Ui ctx={ctxWith()} />)

        fireEvent.click(star(3))
        await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Rating saved.'))
        expect(star(3)).toHaveAttribute('aria-pressed', 'true')
        expect(fetchMock).toHaveBeenLastCalledWith(
            'http://api.test/api/feedback/conversations/c1/rating',
            expect.objectContaining({ method: 'PUT', body: JSON.stringify({ rating: 3 }) })
        )

        fireEvent.click(star(0))
        await waitFor(() => expect(star(0)).toHaveAttribute('aria-pressed', 'true'))
        expect(star(3)).toHaveAttribute('aria-pressed', 'false')

        fireEvent.click(screen.getByTestId('feedback-conversation-rating-clear'))
        await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Rating cleared.'))
        expect(fetchMock).toHaveBeenLastCalledWith(
            'http://api.test/api/feedback/conversations/c1/rating',
            expect.objectContaining({ method: 'DELETE' })
        )
        expect(star(0)).toHaveAttribute('aria-pressed', 'false')
        expect(screen.queryByTestId('feedback-conversation-rating-clear')).toBeNull()
    })

    it('shows saving, then reverts and reports a failed save', async () => {
        let fail: (response: Response) => void = () => {}
        stubFetch(() => new Promise<Response>((resolve) => (fail = resolve)))
        const opened = { id: 'c1', replay: replay({ rating: 4, ratedAt: null }) }
        render(<Ui ctx={ctxWith({ openedConversation: opened })} />)

        fireEvent.click(star(1))
        expect(screen.getByRole('status')).toHaveTextContent('Saving your rating…')
        expect(screen.getByRole('group')).toHaveAttribute('aria-busy', 'true')
        await act(async () => fail(new Response(JSON.stringify({ detail: 'Conversation not found' }), { status: 404 })))

        await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent("Couldn't save your rating."))
        expect(star(4)).toHaveAttribute('aria-pressed', 'true') // what the server still holds
    })

    it('can be put aside without rating, and brought back later', () => {
        render(<Ui ctx={ctxWith()} />)
        fireEvent.click(screen.getByRole('button', { name: 'Hide the conversation rating' }))
        expect(screen.queryByRole('group')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Rate this conversation' }))
        expect(screen.getByRole('group')).toBeInTheDocument()
    })
})
