import { describe, expect, it, vi } from 'vitest'
import { RunAgentError } from '../src/client'
import type { AguiEvent } from '../src/events'
import type { RunAgentInput } from '../src/input'
import { agentRequest, streamAgent, userMessage } from '../src/stream'
import { ApiError } from '../src/transport'

function sse(events: object[], extra = ''): Response {
    const body = events.map(e => `data: ${JSON.stringify(e)}\n\n`).join('') + extra
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } })
}

async function collect(iterable: AsyncIterable<AguiEvent>): Promise<string[]> {
    const types: string[] = []
    for await (const event of iterable) types.push(event.type)
    return types
}

function sentInput(fetchFn: ReturnType<typeof vi.fn>): RunAgentInput {
    return JSON.parse(fetchFn.mock.calls[0][1].body as string) as RunAgentInput
}

describe('agentRequest', () => {
    it('turns text into one user message with fresh IDs and empty defaults', () => {
        const input = agentRequest('hello')
        expect(input.threadId).toBeTruthy()
        expect(input.runId).toBeTruthy()
        expect(input.threadId).not.toBe(input.runId)
        expect(input.messages).toEqual([{ id: expect.any(String), role: 'user', content: 'hello' }])
        expect(input).toMatchObject({ tools: [], context: [], state: {}, forwardedProps: {} })
        expect('resume' in input).toBe(false)
        expect('parentRunId' in input).toBe(false)
        expect(agentRequest('hello').runId).not.toBe(input.runId)
    })

    it('appends the text after earlier messages and reuses the thread', () => {
        const earlier = userMessage('first')
        const input = agentRequest('second', { threadId: 't1', messages: [earlier] })
        expect(input.threadId).toBe('t1')
        expect(input.messages.map(m => m.content)).toEqual(['first', 'second'])
    })

    it('keeps an empty thread ID so the server allocates one', () => {
        expect(agentRequest('hi', { threadId: '' }).threadId).toBe('')
    })

    it('passes a complete input through and lets fields override it', () => {
        const full: RunAgentInput = {
            threadId: 't', runId: 'r', messages: [], tools: [], context: [], state: { a: 1 },
            forwardedProps: {}, resume: [{ interruptId: 'i', status: 'resolved', payload: { approved: true } }],
        }
        expect(agentRequest(full)).toEqual(full)
        expect(agentRequest(full, { runId: 'r2', state: undefined })).toMatchObject({ runId: 'r2', state: { a: 1 } })
    })
})

describe('streamAgent', () => {
    it('yields every event, including post-reply ones, and does not fetch before iteration', async () => {
        const fetchFn = vi.fn(async () => sse([
            { type: 'RUN_STARTED', threadId: 't1', runId: 'r1' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm', delta: 'hi' },
            { type: 'RUN_FINISHED', threadId: 't1', runId: 'r1' },
            { type: 'CUSTOM', name: 'ragbits.suggestions', value: [] },
        ]))
        const run = streamAgent('http://x/agui', 'hi', { threadId: 't1', runId: 'r1', fetchFn })
        expect(fetchFn).not.toHaveBeenCalled()
        expect(await collect(run)).toEqual(['RUN_STARTED', 'TEXT_MESSAGE_CONTENT', 'RUN_FINISHED', 'CUSTOM'])
        expect(run.finished?.type).toBe('RUN_FINISHED')
        expect(run.interrupts).toEqual([])
        expect(sentInput(fetchFn).messages[0]).toMatchObject({ role: 'user', content: 'hi' })
    })

    it('settles overlapping reads in event order, including the end of the stream', async () => {
        const fetchFn = vi.fn(async () => sse([
            { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
            { type: 'RUN_FINISHED', threadId: 't', runId: 'r' },
        ]))
        const run = streamAgent('http://x/agui', 'hi', { threadId: 't', runId: 'r', fetchFn })
        const iterator = run[Symbol.asyncIterator]()
        const reads = await Promise.all([iterator.next(), iterator.next(), iterator.next()])
        expect(reads).toMatchObject([
            { done: false, value: { type: 'RUN_STARTED' } },
            { done: false, value: { type: 'RUN_FINISHED' } },
            { done: true },
        ])
    })

    it('reports the server-assigned thread for reuse', async () => {
        const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
            const { runId } = JSON.parse(init?.body as string) as RunAgentInput
            return sse([{ type: 'RUN_STARTED', threadId: 'srv', runId }, { type: 'RUN_FINISHED', threadId: 'srv', runId }])
        })
        const run = streamAgent('http://x/agui', 'hi', { threadId: '', fetchFn })
        await collect(run)
        expect(run.threadId).toBe('srv')
    })

    it('exposes interrupts from the RUN_FINISHED outcome', async () => {
        const interrupts = [{ id: 'i1', reason: 'confirmation' }]
        const fetchFn = vi.fn(async () => sse([
            { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
            { type: 'RUN_FINISHED', threadId: 't', runId: 'r', outcome: { type: 'interrupt', interrupts } },
        ]))
        const run = streamAgent('http://x/agui', 'hi', { threadId: 't', runId: 'r', fetchFn })
        await collect(run)
        expect(run.interrupts).toEqual(interrupts)
    })

    it('yields RUN_ERROR as an event rather than throwing', async () => {
        const fetchFn = vi.fn(async () => sse([{ type: 'RUN_ERROR', message: 'boom', code: 'x' }]))
        const run = streamAgent('http://x/agui', 'hi', { fetchFn })
        expect(await collect(run)).toEqual(['RUN_ERROR'])
        expect(run.runError?.message).toBe('boom')
    })

    it('throws a typed error for an HTTP refusal', async () => {
        const fetchFn = vi.fn(async () => new Response(JSON.stringify({ detail: 'slow down' }), {
            status: 429, headers: { 'Retry-After': '3' },
        }))
        const error = await collect(streamAgent('http://x/agui', 'hi', { fetchFn })).catch(e => e)
        expect(error).toBeInstanceOf(RunAgentError)
        expect(error).toBeInstanceOf(ApiError)
        expect(error).toMatchObject({ status: 429, detail: 'slow down', retryAfterSeconds: 3 })
    })

    it('yields events received before a protocol failure, then throws', async () => {
        const fetchFn = vi.fn(async () => sse([{ type: 'RUN_STARTED', threadId: 't', runId: 'r' }]))
        const seen: string[] = []
        const error = await (async () => {
            for await (const event of streamAgent('http://x/agui', 'hi', { threadId: 't', runId: 'r', fetchFn })) {
                seen.push(event.type)
            }
        })().catch(e => e)
        expect(seen).toEqual(['RUN_STARTED'])
        expect(error).toBeInstanceOf(RunAgentError)
        expect(error.message).toContain('ended before')
    })

    it('cancel() and breaking out end iteration without an error and abort the request', async () => {
        let aborted: AbortSignal | undefined
        const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
            aborted = init?.signal ?? undefined
            const body = new ReadableStream<Uint8Array>({
                start(controller) {
                    controller.enqueue(new TextEncoder().encode(
                        'data: {"type":"RUN_STARTED","threadId":"t","runId":"r"}\n\n',
                    ))
                },
            })
            return new Response(body, { headers: { 'content-type': 'text/event-stream' } })
        })
        const run = streamAgent('http://x/agui', 'hi', { threadId: 't', runId: 'r', fetchFn })
        const seen: string[] = []
        for await (const event of run) {
            seen.push(event.type)
            break
        }
        expect(seen).toEqual(['RUN_STARTED'])
        expect(aborted?.aborted).toBe(true)

        const other = streamAgent('http://x/agui', 'hi', { fetchFn })
        other.cancel()
        expect(await collect(other)).toEqual([])
    })

    it('an aborted signal ends iteration quietly', async () => {
        const controller = new AbortController()
        controller.abort()
        const fetchFn = vi.fn(async () => sse([]))
        expect(await collect(streamAgent('http://x/agui', 'hi', { fetchFn, signal: controller.signal }))).toEqual([])
    })

    it('can be iterated only once', async () => {
        const run = streamAgent('http://x/agui', 'hi', { fetchFn: vi.fn(async () => sse([])) })
        run[Symbol.asyncIterator]()
        expect(() => run[Symbol.asyncIterator]()).toThrow(TypeError)
    })
})
