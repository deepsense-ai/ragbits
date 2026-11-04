/**
 * Sending again while a finished turn's stream is still open.
 *
 * After `RUN_FINISHED` the server commits the turn whether or not anyone listens, and the stream
 * carries only after-reply work (follow-up suggestions). A send there closes that stream and starts
 * the next turn; a send while the reply is still coming is refused, because a disconnect then
 * cancels the turn.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'
import type { ConnectionState } from '../src/store'
import type { AguiEvent } from '../src/events'

/** Stub fetch with /agui responses that stay open; returns each request's abort signal. */
function stubOpenRuns(): AbortSignal[] {
    const signals: AbortSignal[] = []
    vi.stubGlobal(
        'fetch',
        vi.fn(async (_url: string, init: RequestInit) => {
            signals.push(init.signal as AbortSignal)
            const body = new ReadableStream<Uint8Array>({
                start(controller) {
                    init.signal?.addEventListener('abort', () =>
                        controller.error(new DOMException('aborted', 'AbortError'))
                    )
                },
            })
            return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } })
        })
    )
    return signals
}

function feed(store: ChatStore, ...events: AguiEvent[]): void {
    for (const event of events) store.ingest(event)
    store.flushBuffer()
}

const FINISHED_REPLY: AguiEvent[] = [
    { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' },
    { type: 'TEXT_MESSAGE_START', messageId: 'm1' },
    { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'hi' },
    { type: 'TEXT_MESSAGE_END', messageId: 'm1' },
    { type: 'RUN_FINISHED', threadId: 'c1', runId: 'r1' },
]

afterEach(() => {
    vi.unstubAllGlobals()
})

describe('sending while the finished turn is still streaming', () => {
    it('closes the old run, settles idle in between, and starts the next turn', async () => {
        const signals = stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('first')
        await vi.waitFor(() => expect(signals).toHaveLength(1))
        feed(store, ...FINISHED_REPLY)
        expect(store.getState()).toMatchObject({ phase: 'finishing', connection: 'streaming', replyFinished: true })

        const seen: ConnectionState[] = []
        store.subscribe(() => seen.push(store.getState().connection))
        // After-reply work still in the buffer when the send lands is kept, not dropped.
        store.ingest({ type: 'CUSTOM', name: 'ragbits.followup_messages', value: { messages: ['more?'] } })
        expect(store.sendMessage('second')).toBe(true)

        expect(signals[0].aborted).toBe(true)
        expect(seen).toContain('idle')
        expect(seen.at(-1)).toBe('streaming')
        const log = store.getState().log
        expect(log.some((entry) => entry.type === 'RUN_CANCELLED')).toBe(false)
        expect(log.findIndex((entry) => entry.type === 'CUSTOM')).toBeLessThan(
            log.findIndex((entry) => entry.type === 'USER_MESSAGE' && entry.content === 'second')
        )
        expect(store.getState()).toMatchObject({ phase: 'waiting', replyFinished: false })
        await vi.waitFor(() => expect(signals).toHaveLength(2))
    })

    it('does not let the aborted run settle the run that replaced it', async () => {
        const signals = stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('first')
        await vi.waitFor(() => expect(signals).toHaveLength(1))
        feed(store, ...FINISHED_REPLY)
        store.sendMessage('second')
        await vi.waitFor(() => expect(signals).toHaveLength(2))
        // The aborted fetch reports its close a few ticks later.
        await new Promise((resolve) => setTimeout(resolve, 20))
        expect(store.getState().connection).toBe('streaming')
        feed(store, { type: 'CUSTOM', name: 'ragbits.usage', value: { usage: {} } })
        expect(store.getState().log.at(-1)).toMatchObject({ name: 'ragbits.usage' })
    })

    it.each([
        ['waiting', [] as AguiEvent[]],
        ['responding', FINISHED_REPLY.slice(0, 3)],
    ])('refuses a send while the turn is %s and leaves its run open', async (_phase, events) => {
        const signals = stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('first')
        await vi.waitFor(() => expect(signals).toHaveLength(1))
        feed(store, ...events)
        const before = store.getState().log.length
        expect(store.sendMessage('second')).toBe(false)
        expect(signals[0].aborted).toBe(false)
        expect(store.getState().log).toHaveLength(before)
    })

    it('keeps refusing after a run that ended in an error rather than finishing', async () => {
        const signals = stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('first')
        await vi.waitFor(() => expect(signals).toHaveLength(1))
        feed(store, { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' }, { type: 'RUN_ERROR', message: 'boom' })
        expect(store.getState()).toMatchObject({ phase: 'finishing', replyFinished: false })
        store.sendMessage('second')
        expect(signals[0].aborted).toBe(false)
    })

    it('stops treating the reply as finished once a terminal error follows it', async () => {
        const signals = stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('first')
        await vi.waitFor(() => expect(signals).toHaveLength(1))
        feed(store, ...FINISHED_REPLY, { type: 'RUN_ERROR', message: 'not saved', code: 'turn_not_saved' })
        expect(store.getState().replyFinished).toBe(false)
        store.sendMessage('second')
        expect(signals[0].aborted).toBe(false)
    })
})

describe('turn admission notes', () => {
    it('keeps the turn waiting, with its reason, until the run starts', async () => {
        stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('hi')
        feed(store, { type: 'CUSTOM', name: 'ragbits.turn_waiting', value: { reason: 'previous_turn_saving' } })
        expect(store.getState().phase).toBe('waiting')
        expect(store.getState().conversation.waitingReason).toBe('previous_turn_saving')
        expect(store.getState().conversation.items.map((item) => item.kind)).toEqual(['user'])

        feed(store, { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' })
        expect(store.getState().conversation.waitingReason).toBeNull()
        store.dispose()
    })

    it('records an unsaved previous turn without ending or erroring this one', async () => {
        stubOpenRuns()
        const store = new ChatStore({ url: 'http://x/agui' })
        store.sendMessage('hi')
        feed(
            store,
            { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' },
            { type: 'CUSTOM', name: 'ragbits.turn_not_saved', value: { message: 'not saved' } }
        )
        const { phase, conversation } = store.getState()
        expect(phase).toBe('waiting')
        expect(conversation).toMatchObject({ status: 'running', error: null, turnNotSaved: 'not saved' })
        expect(conversation.items.map((item) => item.kind)).toEqual(['user'])

        feed(store, ...FINISHED_REPLY.slice(1))
        store.sendMessage('next')
        expect(store.getState().conversation.turnNotSaved).toBeNull()
        store.dispose()
    })
})
