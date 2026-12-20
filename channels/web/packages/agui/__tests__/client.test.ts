import { afterEach, describe, expect, it, vi } from 'vitest'
import { RunAgentError, runAgent } from '../src/client'
import type { RunAgentInput } from '../src/input'
import { ChatStore } from '../src/store'

const INPUT: RunAgentInput = {
    threadId: 't1',
    runId: 'r1',
    messages: [],
    tools: [],
    context: [],
    state: {},
    forwardedProps: {},
}

function stream(body: string) {
    return new Response(body, { headers: { 'content-type': 'text/event-stream; charset=utf-8' } })
}

afterEach(() => vi.unstubAllGlobals())

describe('runAgent transport failures reach the handlers', () => {
    it('a network failure (rejected fetch) hits onError and closes exactly once', async () => {
        const onError = vi.fn()
        const onClose = vi.fn()
        runAgent(
            'http://x/agui',
            INPUT,
            { onEvent: vi.fn(), onError, onClose },
            {
                fetchFn: async () => {
                    // What a CORS rejection or a dead server looks like from page JS.
                    throw new TypeError('Failed to fetch')
                },
            }
        )
        await vi.waitFor(() => expect(onError).toHaveBeenCalledOnce())
        expect(onError.mock.calls[0][0].message).toContain('Failed to fetch')
        expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('a non-2xx response with no JSON body falls back to the status', async () => {
        const onError = vi.fn()
        runAgent(
            'http://x/agui',
            INPUT,
            { onEvent: vi.fn(), onError, onClose: vi.fn() },
            {
                fetchFn: async () =>
                    new Response('not JSON', { status: 401, statusText: 'Unauthorized' }),
            }
        )
        await vi.waitFor(() => expect(onError).toHaveBeenCalledOnce())
        expect(onError.mock.calls[0][0].message).toContain('401')
    })

    it("surfaces FastAPI's detail from a non-2xx response body", async () => {
        const onError = vi.fn()
        runAgent(
            'http://x/agui',
            INPUT,
            { onEvent: vi.fn(), onError, onClose: vi.fn() },
            {
                fetchFn: async () =>
                    new Response(JSON.stringify({ detail: 'request body too large' }), { status: 413, statusText: 'Request Entity Too Large' }),
            }
        )
        await vi.waitFor(() => expect(onError).toHaveBeenCalledOnce())
        // the server's reason reaches the UI, not the bare status line
        expect(onError.mock.calls[0][0].message).toBe('request body too large')
    })

    it('tags a 401 with its status so callers can detect expired auth', async () => {
        const onError = vi.fn()
        runAgent(
            'http://x/agui',
            INPUT,
            { onEvent: vi.fn(), onError, onClose: vi.fn() },
            {
                fetchFn: async () =>
                    new Response(JSON.stringify({ detail: 'token expired' }), { status: 401, statusText: 'Unauthorized' }),
            }
        )
        await vi.waitFor(() => expect(onError).toHaveBeenCalledOnce())
        const error = onError.mock.calls[0][0]
        expect(error).toBeInstanceOf(RunAgentError)
        expect(error.status).toBe(401)
        expect(error.message).toBe('token expired')
    })

    it('a deliberate abort closes without an error', async () => {
        const onError = vi.fn()
        const onClose = vi.fn()
        const cancel = runAgent(
            'http://x/agui',
            INPUT,
            { onEvent: vi.fn(), onError, onClose },
            {
                fetchFn: (_url, init) =>
                    new Promise((_, reject) => {
                        init?.signal?.addEventListener('abort', () =>
                            reject(new DOMException('aborted', 'AbortError'))
                        )
                    }),
            }
        )
        cancel()
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledTimes(1))
        expect(onError).not.toHaveBeenCalled()
    })
})

describe('a run that cannot reach the server is visible in the conversation', () => {
    it('renders an error item instead of an agent that never replies', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => {
                throw new TypeError('Failed to fetch')
            })
        )
        const store = new ChatStore({ url: 'http://unreachable.invalid/agui' })

        store.sendMessage('hello?')

        await vi.waitFor(() => {
            const items = store.getState().conversation.items
            expect(items.some((item) => item.kind === 'error')).toBe(true)
        })
        expect(store.getState().conversation.status).toBe('error')
        store.dispose()
    })
})


it('streams through the shared fetch policy with case-insensitive header overrides', async () => {
    const fetchFn = vi.fn(async () => stream('data: {"type":"RUN_FINISHED"}\n\n'))
    const onEvent = vi.fn()
    const onError = vi.fn()
    const onClose = vi.fn()
    runAgent('https://example.test/app/agui', INPUT, { onEvent, onError, onClose }, {
        headers: { Authorization: 'Bearer test', Accept: 'text/event-stream' },
        fetchFn,
    })
    await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(fetchFn).toHaveBeenCalledWith('https://example.test/app/agui', expect.objectContaining({
        credentials: 'include',
        headers: { 'content-type': 'application/json', accept: 'text/event-stream', authorization: 'Bearer test' },
    }))
    expect(onEvent).toHaveBeenCalledWith({ type: 'RUN_FINISHED' })
    expect(onError).not.toHaveBeenCalled()
})

it.each(['{broken', 'null', '{}', '{"type":"RUN_STARTED"}'])(
    'reports malformed or unfinished streams once (%s)', async (data) => {
        const onError = vi.fn()
        const onClose = vi.fn()
        runAgent('/agui', INPUT, { onEvent: vi.fn(), onError, onClose }, {
            fetchFn: async () => stream(`: heartbeat\n\ndata: ${data}\n\n`),
        })
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
        expect(onError).toHaveBeenCalledOnce()
        expect(onError.mock.calls[0][0]).toBeInstanceOf(RunAgentError)
    }
)

it('delivers an in-band failure and closes without a second transport error', async () => {
    const onEvent = vi.fn()
    const onError = vi.fn()
    const onClose = vi.fn()
    runAgent('/agui', INPUT, { onEvent, onError, onClose }, {
        fetchFn: async () => stream(': heartbeat\n\ndata: {"type":"RUN_ERROR","message":"failed"}\n\n'),
    })
    await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(onEvent).toHaveBeenCalledOnce()
    expect(onError).not.toHaveBeenCalled()
})

describe('live event validation', () => {
    const started = { type: 'RUN_STARTED', threadId: 't1', runId: 'r1' }
    const finished = { type: 'RUN_FINISHED', threadId: 't1', runId: 'r1' }
    const frames = (...events: unknown[]) => events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('')

    it.each([
        started,
        { ...started, runId: 'foreign' },
        { ...finished, threadId: 'other' },
        { ...finished, runId: 'other' },
        { ...finished, outcome: { type: 'interrupt', interrupts: [] } },
        { type: 'RUN_ERROR', runId: 'other', message: 'error' },
        { type: 'RUN_ERROR', message: 123 },
        { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm', delta: 123 },
        { type: 'MESSAGES_SNAPSHOT', messages: [null] },
        { type: 'MESSAGES_SNAPSHOT', messages: [{ role: 'assistant', toolCalls: [null] }] },
        { type: 'MESSAGES_SNAPSHOT', messages: [{ role: 'assistant', toolCalls: {} }] },
        { type: 'USER_MESSAGE', content: 'not sent' },
        { type: 'CONFIRMATION_RESPONSE', confirmed: true },
        { type: 'RUN_CANCELLED' },
        { type: 'STATE_DELTA', delta: {} },
    ])('refuses a malformed or unrelated $type before delivering it (%j)', async event => {
        const onEvent = vi.fn()
        const onError = vi.fn()
        const onClose = vi.fn()
        runAgent('/agui', INPUT, { onEvent, onError, onClose }, {
            fetchFn: async () => stream(frames(started, event, finished)),
        })
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
        expect(onEvent.mock.calls).toEqual([[started]])
        expect(onError).toHaveBeenCalledOnce()
        expect(onError.mock.calls[0][0]).toBeInstanceOf(RunAgentError)
    })

    it.each(['t1', 'changed'])('tracks a server-assigned thread through finish (%s)', async threadId => {
        const onEvent = vi.fn()
        const onError = vi.fn()
        const onClose = vi.fn()
        runAgent('/agui', { ...INPUT, threadId: '' }, { onEvent, onError, onClose }, {
            fetchFn: async () => stream(frames(started, { ...finished, threadId })),
        })
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
        expect(onEvent.mock.calls[0][0]).toEqual(started)
        expect(onEvent).toHaveBeenCalledTimes(threadId === 't1' ? 2 : 1)
        expect(onError).toHaveBeenCalledTimes(threadId === 't1' ? 0 : 1)
    })

    it('keeps post-reply events and a late persistence failure', async () => {
        const events = [
            started, finished,
            { type: 'CUSTOM', name: 'ragbits.followup_messages', value: { messages: ['more?'] } },
            { type: 'RUN_ERROR', message: 'not saved', code: 'turn_not_saved' },
        ]
        const onEvent = vi.fn()
        const onError = vi.fn()
        const onClose = vi.fn()
        runAgent('/agui', INPUT, { onEvent, onError, onClose }, {
            fetchFn: async () => stream(frames(...events)),
        })
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
        expect(onEvent.mock.calls).toEqual(events.map(event => [event]))
        expect(onError).not.toHaveBeenCalled()
    })

    it('stops within a buffered chunk and cancels an injected reader', async () => {
        const onError = vi.fn()
        const onClose = vi.fn()
        const cancelReader = vi.fn()
        const body = new ReadableStream({
            start(sink) { sink.enqueue(new TextEncoder().encode(frames(started, finished))) },
            cancel: cancelReader,
        })
        const onEvent = vi.fn(() => cancel())
        const cancel = runAgent('/agui', INPUT, { onEvent, onError, onClose }, {
            fetchFn: async () => new Response(body, { headers: { 'content-type': 'text/event-stream' } }),
        })
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
        expect(onEvent.mock.calls).toEqual([[started]])
        expect(cancelReader).toHaveBeenCalledOnce()
        expect(onError).not.toHaveBeenCalled()
    })

    it('rejects a JSON response even if its body looks like SSE', async () => {
        const onEvent = vi.fn()
        const onError = vi.fn()
        const onClose = vi.fn()
        runAgent('/agui', INPUT, { onEvent, onError, onClose }, {
            fetchFn: async () => new Response(frames(finished), { headers: { 'content-type': 'application/json' } }),
        })
        await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
        expect(onEvent).not.toHaveBeenCalled()
        expect(onError.mock.calls[0][0].message).toContain('text/event-stream')
    })
})

it('keeps sending to the same conversation when a legacy server omits lifecycle IDs', async () => {
    const requests: RunAgentInput[] = []
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
        requests.push(JSON.parse(String(init.body)))
        return stream('data: {"type":"RUN_STARTED"}\n\ndata: {"type":"RUN_FINISHED"}\n\n')
    })
    const store = new ChatStore({ url: '/agui' })
    store.sendMessage('first')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    store.sendMessage('second')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    expect(requests[1].threadId).toBe(requests[0].threadId)
    expect(requests[1].runId).not.toBe(requests[0].runId)
    expect(store.getState().conversation.runId).toBe(requests[1].runId)
})
