import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ReplayTurn } from '@ragbits/agui'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPlugin, ChatPluginUiContext } from '../src/plugins'

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

const turn: ReplayTurn = {
    user: { message_id: 'user-1', content: 'Draw the retry queue' },
    events: [
        { type: 'RUN_STARTED', threadId: 'c1', runId: 'run-1' },
        { type: 'TEXT_MESSAGE_START', messageId: 'reply-1', role: 'assistant' },
        { type: 'TEXT_MESSAGE_CONTENT', messageId: 'reply-1', delta: 'Here it is.' },
        { type: 'TEXT_MESSAGE_END', messageId: 'reply-1' },
        { type: 'RUN_FINISHED', threadId: 'c1', runId: 'run-1' },
    ],
}

/** The message id of every row scrolled into view; jsdom implements neither scroll method. */
function spyOnScrolls() {
    const scrolled = vi.fn()
    Element.prototype.scrollTo ??= () => {}
    Element.prototype.scrollIntoView ??= () => {}
    vi.spyOn(Element.prototype, 'scrollTo').mockImplementation(() => {})
    vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(function (this: Element) {
        scrolled((this as HTMLElement).dataset.messageId)
    })
    return scrolled
}

function captureContext() {
    let latest: ChatPluginUiContext | undefined
    const plugin: ChatPlugin = {
        name: 'probe',
        Ui: ({ ctx }) => {
            latest = ctx
            return null
        },
    }
    return { plugin, ctx: () => latest! }
}

it('opens a conversation at the message a plugin names, and marks it', async () => {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
            if (url.endsWith('/api/config')) return json({})
            if (url.includes('/api/conversations/replay')) return json({ turns: [turn] })
            return json({ conversations: [] })
        })
    )
    const scrolled = spyOnScrolls()
    const { plugin, ctx } = captureContext()
    render(<ChatWidget url="/agui" plugins={[plugin]} />)
    await screen.findByLabelText('Message the agent')

    await act(async () => {
        await ctx().openConversation('c1', { messageId: 'user-1' })
    })

    await waitFor(() => expect(scrolled).toHaveBeenCalledWith('user-1'))
    const row = document.querySelector<HTMLElement>('[data-message-id="user-1"]')!
    expect(row.dataset.revealed).toBe('true')
    expect(document.querySelector('[data-message-id="reply-1"]')).not.toHaveAttribute('data-revealed')
})

it('scrolls the conversation on screen to the message without opening it again', async () => {
    const fetchMock = vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json({})
        if (url.includes('/api/conversations/replay')) return json({ turns: [turn] })
        return json({ conversations: [] })
    })
    vi.stubGlobal('fetch', fetchMock)
    const scrolled = spyOnScrolls()
    const { plugin, ctx } = captureContext()
    render(<ChatWidget url="/agui" plugins={[plugin]} />)
    await screen.findByLabelText('Message the agent')
    await act(async () => {
        await ctx().openConversation('c1')
    })
    await screen.findByText('Here it is.')
    const replays = () => fetchMock.mock.calls.filter(([url]) => url.includes('/replay')).length
    const before = replays()

    await act(async () => {
        await ctx().openConversation('c1', { messageId: 'reply-1' })
    })

    await waitFor(() => expect(scrolled).toHaveBeenCalledWith('reply-1'))
    expect(replays()).toBe(before)
})

it('opens the earlier steps a message was folded into before scrolling to it', async () => {
    const worked: ReplayTurn = {
        user: { message_id: 'user-1', content: 'Check the queue' },
        events: [
            { type: 'RUN_STARTED', threadId: 'c1', runId: 'run-1' },
            { type: 'TEXT_MESSAGE_START', messageId: 'note-1', role: 'assistant' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'note-1', delta: 'Let me look.' },
            { type: 'TEXT_MESSAGE_END', messageId: 'note-1' },
            { type: 'TOOL_CALL_START', toolCallId: 'call-1', toolCallName: 'read_queue' },
            { type: 'TOOL_CALL_END', toolCallId: 'call-1' },
            { type: 'TEXT_MESSAGE_START', messageId: 'reply-1', role: 'assistant' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'reply-1', delta: 'It is empty.' },
            { type: 'TEXT_MESSAGE_END', messageId: 'reply-1' },
            { type: 'RUN_FINISHED', threadId: 'c1', runId: 'run-1' },
        ],
    }
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
            if (url.endsWith('/api/config')) return json({})
            if (url.includes('/api/conversations/replay')) return json({ turns: [worked] })
            return json({ conversations: [] })
        })
    )
    const scrolled = spyOnScrolls()
    const { plugin, ctx } = captureContext()
    render(<ChatWidget url="/agui" plugins={[plugin]} />)
    await screen.findByLabelText('Message the agent')

    await act(async () => {
        await ctx().openConversation('c1', { messageId: 'note-1' })
    })

    await waitFor(() => expect(scrolled).toHaveBeenCalledWith('note-1'))
    expect(screen.getByRole('button', { name: /Earlier steps/ })).toHaveAttribute('aria-expanded', 'true')
})

it('hands plugins the listing the sidebar shows', async () => {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
            if (url.endsWith('/api/config')) return json({})
            return json({ conversations: [{ conversation_id: 'c1', title: 'Stored title' }] })
        })
    )
    const { plugin, ctx } = captureContext()
    render(<ChatWidget url="/agui" plugins={[plugin]} />)
    await screen.findByLabelText('Message the agent')
    const listing = await ctx().listConversations!()
    expect(listing.conversations.map((row) => row.conversationId)).toEqual(['c1'])
})
