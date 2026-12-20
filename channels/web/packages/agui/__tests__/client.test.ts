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
    const fetchFn = vi.fn(async () => new Response('data: {"type":"RUN_FINISHED"}\n\n'))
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
            fetchFn: async () => new Response(`: heartbeat\n\ndata: ${data}\n\n`),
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
        fetchFn: async () => new Response(': heartbeat\n\ndata: {"type":"RUN_ERROR","message":"failed"}\n\n'),
    })
    await vi.waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(onEvent).toHaveBeenCalledOnce()
    expect(onError).not.toHaveBeenCalled()
})
