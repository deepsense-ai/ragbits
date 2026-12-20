import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src'
import { MemorySavedNotice } from '../src/MemorySavedNotice'

Element.prototype.scrollTo = () => {}

const json = (body: unknown) => new Response(JSON.stringify(body), {
    headers: { 'content-type': 'application/json' },
})

const ASK = { default: 'ask', allowed: ['ask', 'auto'] }

const proposed = (id: string) => ({
    type: 'CUSTOM', name: 'memory.proposed',
    value: { proposal_id: id, summary: `Proposal ${id}`, action: 'create' },
})

const waiting = (id: string) => ({
    id, conversation_id: 'conversation', action: 'create', type: 'preference',
    content: `Proposal ${id}`, target_id: null,
    created_at: '2026-10-16T00:00:00Z', expires_at: '2026-10-23T00:00:00Z',
})

function network(
    enabled = true,
    proposals: unknown[] | ((read: number) => Response) = [],
    consent?: unknown,
    replayed: unknown[] = [],
    turn: { type: string; [key: string]: unknown }[] = [],
) {
    const writes: { url: string; token: string | undefined }[] = []
    const reads: { url: string; token: string | undefined }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith('/api/config')) return json({ features: { memory: { enabled, consent } } })
        if (/\/api\/memory\/proposals(\?|$)/.test(url)) {
            reads.push({ url, token: (init?.headers as Record<string, string>)?.Authorization })
            return typeof proposals === 'function' ? proposals(reads.length) : json({ proposals })
        }
        if (url.endsWith('/agui')) {
            const { threadId, runId } = JSON.parse(String(init?.body))
            const events = turn.map(event => event.type === 'RUN_STARTED' || event.type === 'RUN_FINISHED'
                ? { ...event, threadId, runId }
                : event)
            return new Response(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''), {
                headers: { 'content-type': 'text/event-stream' },
            })
        }
        if (url.includes('/api/conversations/')) return json({
            owned: true,
            permission: 'write',
            turns: [{
                user: { message_id: 'user', content: 'Remember these' },
                events: [
                    ...['first', 'second'].map((id) => ({
                        type: 'CUSTOM', name: 'memory.saved',
                        value: { memory_id: id, summary: `Memory ${id}` },
                    })),
                    ...replayed,
                ],
            }],
        })
        if (url.includes('/api/memory?') && init?.method === 'DELETE') {
            writes.push({ url, token: (init.headers as Record<string, string>)?.Authorization })
            return new Response(null, { status: 204 })
        }
        throw new Error(`Unexpected request: ${url}`)
    }))
    return { writes, reads }
}

function Widget({ origin, token, extra = [] }: { origin: string; token: string; extra?: ChatPlugin[] }) {
    return <ChatWidget url={`${origin}/agui`} apiUrl={origin} token={token}
        variant="embedded" conversationId="conversation" plugins={[plugin, ...extra]} />
}

/** A plugin that hands the test the widget's context, to send a turn through the real store. */
function probe(): { plugin: ChatPlugin; context: () => ChatPluginUiContext | undefined } {
    let current: ChatPluginUiContext | undefined
    return {
        plugin: { name: 'memory-test-probe', Ui: ({ ctx }) => { current = ctx; return null } },
        context: () => current,
    }
}

async function remove(container: HTMLElement, index: number) {
    const notices = await within(container).findAllByTestId('memory-saved-notice')
    fireEvent.click(within(notices[index]).getByRole('button', { name: 'Delete' }))
    await within(notices[index]).findByText('Removed')
}

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

describe('memory renderer services', () => {
    it.each(['first', 'second'])('keeps each widget client isolated when the %s widget unmounts', async (unmounted) => {
        const { writes } = network()
        const first = render(<Widget origin="https://first.test/prefix" token="first-token" />)
        const second = render(<Widget origin="https://second.test" token="second-token" />)
        await within(first.container).findAllByTestId('memory-saved-notice')
        await within(second.container).findAllByTestId('memory-saved-notice')
        expect(writes).toEqual([]) // Replaying a saved marker never mutates memory.
        await remove(first.container, 0)
        await remove(second.container, 0)
        const survivor = unmounted === 'first' ? second : first
        ;(unmounted === 'first' ? first : second).unmount()
        await remove(survivor.container, 1)
        expect(writes).toEqual([
            { url: 'https://first.test/prefix/api/memory?memory_id=first', token: 'Bearer first-token' },
            { url: 'https://second.test/api/memory?memory_id=first', token: 'Bearer second-token' },
            unmounted === 'first'
                ? { url: 'https://second.test/api/memory?memory_id=second', token: 'Bearer second-token' }
                : { url: 'https://first.test/prefix/api/memory?memory_id=second', token: 'Bearer first-token' },
        ])
    })

    it('uses the replacement credentials and origin after the host changes them', async () => {
        const { writes } = network()
        const widget = render(<Widget origin="https://old.test" token="old" />)
        await remove(widget.container, 0)
        widget.rerender(<Widget origin="https://new.test/prefix" token="new" />)
        await waitFor(() => expect(within(widget.container).queryByText('Removed')).toBeNull())
        await remove(widget.container, 0)
        expect(writes).toEqual([
            { url: 'https://old.test/api/memory?memory_id=first', token: 'Bearer old' },
            { url: 'https://new.test/prefix/api/memory?memory_id=first', token: 'Bearer new' },
        ])
    })

    it('keeps a replay readable without enabling a disabled feature', async () => {
        const { writes } = network(false)
        const widget = render(<Widget origin="https://disabled.test" token="token" />)
        const notices = await within(widget.container).findAllByTestId('memory-saved-notice')
        expect(within(notices[0]).getByText('Memory first')).toBeInTheDocument()
        expect(within(notices[0]).getByRole('button', { name: 'Delete' })).toBeDisabled()
        expect(writes).toEqual([])
    })

    it('shows a reopened conversation\'s waiting proposals above the composer', async () => {
        const { reads } = network(true, [waiting('p1')], ASK)
        const widget = render(<Widget origin="https://ask.test" token="token" />)
        const strip = await within(widget.container).findByTestId('memory-pending-proposals')
        expect(within(strip).getByText('Proposal p1')).toBeInTheDocument()
        expect(reads[0]).toEqual({
            url: 'https://ask.test/api/memory/proposals',
            token: 'Bearer token',
        })
    })

    it('settles a restored card whose proposal no longer waits', async () => {
        const { reads } = network(true, [], ASK, [proposed('answered')])
        const widget = render(<Widget origin="https://ask.test" token="token" />)
        const card = await within(widget.container).findByTestId('memory-proposal')
        await waitFor(() => expect(reads).toHaveLength(1))
        await waitFor(() => expect(card).toHaveAttribute('data-state', 'closed'))
        expect(within(card).queryByRole('button')).toBeNull()
    })

    it('shows a waiting proposal once: on its restored card, not again above the composer', async () => {
        const { reads } = network(true, [waiting('p1')], ASK, [proposed('p1')])
        const widget = render(<Widget origin="https://ask.test" token="token" />)
        const card = await within(widget.container).findByTestId('memory-proposal')
        await waitFor(() => expect(reads).toHaveLength(1))
        expect(card).toHaveAttribute('data-state', 'waiting')
        expect(within(widget.container).queryByTestId('memory-pending-proposals')).toBeNull()
    })

    it('keeps a fresh card answerable in a later turn, even when the reload after it fails', async () => {
        const { reads } = network(
            true,
            (read) => (read === 1 ? json({ proposals: [] }) : new Response(null, { status: 500 })),
            ASK,
            [],
            [
                { type: 'RUN_STARTED' },
                { type: 'TEXT_MESSAGE_START', messageId: 'reply-2', role: 'assistant' },
                { type: 'TEXT_MESSAGE_CONTENT', messageId: 'reply-2', delta: 'Noted' },
                { type: 'TEXT_MESSAGE_END', messageId: 'reply-2' },
                { type: 'RUN_FINISHED' },
                proposed('fresh'),
            ],
        )
        const observer = probe()
        const widget = render(<Widget origin="https://ask.test" token="token" extra={[observer.plugin]} />)
        await within(widget.container).findAllByTestId('memory-saved-notice')
        await waitFor(() => expect(reads).toHaveLength(1))

        observer.context()?.store.sendMessage('Remember that I like tea')

        const card = await within(widget.container).findByTestId('memory-proposal')
        await waitFor(() => expect(reads).toHaveLength(2))
        expect(card).toHaveAttribute('data-state', 'waiting')
        expect(within(card).getAllByRole('button')).toHaveLength(2)
    })

    it('asks for no proposals where the deployment only saves at once', async () => {
        const { reads } = network(true, [waiting('p1')])
        const widget = render(<Widget origin="https://auto.test" token="token" />)
        await within(widget.container).findAllByTestId('memory-saved-notice')
        expect(reads).toEqual([])
    })

    it('renders a standalone notice without a client as read-only', () => {
        const notice = render(<MemorySavedNotice item={{ kind: 'custom', key: 'k', name: 'memory.saved',
            data: { memory_id: 'm', summary: 'Standalone memory' } }} />)
        expect(within(notice.container).getByText('Standalone memory')).toBeInTheDocument()
        expect(within(notice.container).getByRole('button', { name: 'Delete' })).toBeDisabled()
    })
})
