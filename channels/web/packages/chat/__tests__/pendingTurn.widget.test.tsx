import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPlugin, ChatPluginUiContext } from '../src/plugins'

Element.prototype.scrollTo = () => {}

/**
 * The wiring the piece-by-piece tests cannot see: that the widget reads the turn phase off the
 * store and hands it to the timeline and the composer. Three lines, and the kind that breaks
 * without any unit test noticing.
 */

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
        status,
        headers: { 'content-type': 'application/json' },
    })

function observePlugin() {
    let current: ChatPluginUiContext
    const plugin: ChatPlugin = {
        name: 'observe',
        Ui: ({ ctx }) => {
            current = ctx
            return null
        },
    }
    return { plugins: [plugin], context: () => current }
}

/** An /agui response whose body stays open until the test pushes frames into it. */
function openStream() {
    let push!: (frame: string) => void
    let close!: () => void
    const body = new ReadableStream<Uint8Array>({
        start(controller) {
            const encoder = new TextEncoder()
            push = (frame) => controller.enqueue(encoder.encode(`data: ${frame}\n\n`))
            close = () => controller.close()
        },
    })
    const response = new Response(body, {
        status: 200,
        headers: { 'content-type': 'text/event-stream' },
    })
    let ids: { threadId: string; runId: string }
    function respond(init: RequestInit) {
        const { threadId, runId } = JSON.parse(String(init.body))
        ids = { threadId, runId }
        return response
    }
    const lifecycle = (type: 'RUN_STARTED' | 'RUN_FINISHED') => push(JSON.stringify({ type, ...ids }))
    return { respond, push, close, lifecycle }
}

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

describe('the widget shows what the turn is waiting for', () => {
    it('walks the pending row through the turn and takes Stop away once the reply is done', async () => {
        const stream = openStream()
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init: RequestInit) => {
                if (url.endsWith('/api/config')) return json({})
                if (url.includes('/agui')) return stream.respond(init)
                return json({})
            })
        )
        const observer = observePlugin()
        render(<ChatWidget url="/agui" variant="embedded" plugins={observer.plugins} />)
        await waitFor(() => expect(observer.context()).toBeDefined())
        const store = observer.context().store

        // Nothing in flight: no indicator at all.
        expect(screen.queryByRole('status')).toBeNull()

        await act(async () => {
            store.sendMessage('hello')
        })
        // The wait the user complains about — visible from the send, not from the first token.
        expect(await screen.findByRole('status')).toHaveTextContent(/working on it/i)
        expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()

        await act(async () => {
            stream.lifecycle('RUN_STARTED')
            stream.push(JSON.stringify({ type: 'TEXT_MESSAGE_START', messageId: 'm1' }))
            stream.push(
                JSON.stringify({ type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'hi' })
            )
        })
        // Output is its own feedback: the indicator gets out of the way.
        await waitFor(() => expect(screen.queryByRole('status')).toBeNull())
        expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()

        await act(async () => {
            stream.push(JSON.stringify({ type: 'TEXT_MESSAGE_END', messageId: 'm1' }))
            stream.lifecycle('RUN_FINISHED')
        })
        // The reply is complete but the server still holds the conversation: say so, and stop
        // offering to stop a reply that already finished.
        expect(await screen.findByRole('status')).toHaveTextContent(/finishing up/i)
        expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull()

        await act(async () => {
            stream.close()
        })
        await waitFor(() => expect(screen.queryByRole('status')).toBeNull())
    })

    it('says the turn waits on the previous reply being saved', async () => {
        const stream = openStream()
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init: RequestInit) => (url.includes('/agui') ? stream.respond(init) : json({})))
        )
        const observer = observePlugin()
        render(<ChatWidget url="/agui" variant="embedded" plugins={observer.plugins} />)
        await waitFor(() => expect(observer.context()).toBeDefined())
        const store = observer.context().store

        await act(async () => {
            store.sendMessage('hello')
            stream.push(
                JSON.stringify({ type: 'CUSTOM', name: 'ragbits.turn_waiting', value: { reason: 'previous_turn_saving' } })
            )
        })
        await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/saving previous reply/i))

        await act(async () => {
            stream.lifecycle('RUN_STARTED')
        })
        await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/working on it/i))
    })
})

describe('the widget once the reply is done but its stream is still open', () => {
    it('shows the follow-ups and lets the writer send, closing the old stream first', async () => {
        const first = openStream()
        const second = openStream()
        const signals: AbortSignal[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init: RequestInit) => {
                if (!url.includes('/agui')) return json({})
                signals.push(init?.signal as AbortSignal)
                return signals.length === 1 ? first.respond(init) : second.respond(init)
            })
        )
        const observer = observePlugin()
        render(<ChatWidget url="/agui" variant="embedded" plugins={observer.plugins} />)
        await waitFor(() => expect(observer.context()).toBeDefined())
        const store = observer.context().store

        await act(async () => {
            store.sendMessage('hello')
            first.lifecycle('RUN_STARTED')
            first.push(JSON.stringify({ type: 'TEXT_MESSAGE_START', messageId: 'm1' }))
            first.push(JSON.stringify({ type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'hi' }))
            first.push(
                JSON.stringify({ type: 'CUSTOM', name: 'ragbits.followup_messages', value: { messages: ['Tell me more'] } })
            )
        })
        // Still replying: no chips, no sending.
        await waitFor(() => expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument())
        expect(screen.queryByRole('button', { name: 'Tell me more' })).toBeNull()

        await act(async () => {
            first.push(JSON.stringify({ type: 'TEXT_MESSAGE_END', messageId: 'm1' }))
            first.lifecycle('RUN_FINISHED')
            first.push(
                JSON.stringify({ type: 'CUSTOM', name: 'ragbits.followup_messages', value: { messages: ['Tell me more'] } })
            )
        })
        const chip = await screen.findByRole('button', { name: 'Tell me more' })
        expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull()
        expect(store.getState().connection).toBe('streaming')

        await act(async () => {
            fireEvent.click(chip)
        })
        expect(signals[0].aborted).toBe(true)
        await waitFor(() => expect(signals).toHaveLength(2))
        expect(store.getState().phase).toBe('waiting')
    })

    it('enables typing and the Send key', async () => {
        const stream = openStream()
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init: RequestInit) => (url.includes('/agui') ? stream.respond(init) : json({})))
        )
        const observer = observePlugin()
        render(<ChatWidget url="/agui" variant="embedded" plugins={observer.plugins} />)
        await waitFor(() => expect(observer.context()).toBeDefined())
        const store = observer.context().store

        await act(async () => {
            store.sendMessage('hello')
            stream.lifecycle('RUN_STARTED')
            stream.lifecycle('RUN_FINISHED')
        })
        await waitFor(() => expect(store.getState().replyFinished).toBe(true))
        fireEvent.change(screen.getByLabelText('Message the agent'), { target: { value: 'next' } })
        expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled()
    })
})
