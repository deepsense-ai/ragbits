import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, RunAgentError, createClient, newId, type AguiEvent, type RunAgentInput } from '../src'

afterEach(() => vi.unstubAllGlobals())

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

function sse(events: object[]): Response {
    const body = events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('')
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } })
}

function input(): RunAgentInput {
    return {
        threadId: 't1', runId: 'r1',
        messages: [{ id: newId(), role: 'user', content: 'hi' }],
        tools: [], context: [], state: {}, forwardedProps: {},
    }
}

describe('createClient', () => {
    it('routes every feature beneath the proxy prefix with the shared headers and fetch', async () => {
        const fetchFn = vi.fn(async (url: RequestInfo | URL) => {
            const path = String(url)
            if (path.endsWith('/api/config')) return json({ ui: { title: 'Pets' } })
            if (path.endsWith('/api/connections')) return json({ connections: [{ id: 'cal' }] })
            return json({ conversations: [] })
        })
        const globalFetch = vi.fn()
        vi.stubGlobal('fetch', globalFetch)
        const client = createClient({ baseUrl: 'https://host/assistant/', headers: { Authorization: 'Bearer t' }, fetchFn })

        expect(client.baseUrl).toBe('https://host/assistant')
        expect(client.aguiUrl).toBe('https://host/assistant/agui')
        expect((await client.configuration()).title).toBe('Pets')
        expect(await client.history.list()).toEqual([])
        expect((await client.connections.list()).map(c => c.id)).toEqual(['cal'])
        await client.request('/api/custom')

        expect(fetchFn.mock.calls.map(([url]) => url)).toEqual([
            'https://host/assistant/api/config',
            'https://host/assistant/api/conversations',
            'https://host/assistant/api/connections',
            'https://host/assistant/api/custom',
        ])
        for (const [, init] of fetchFn.mock.calls as unknown as [string, RequestInit][]) {
            expect(init).toMatchObject({ credentials: 'include', headers: { Authorization: 'Bearer t' } })
        }
        expect(globalFetch).not.toHaveBeenCalled()
    })

    it('refuses a route outside the base before sending credentials', async () => {
        const fetchFn = vi.fn()
        const client = createClient({ baseUrl: '/assistant', headers: { Authorization: 'Bearer t' }, fetchFn })
        await expect(client.request('//evil.test/api')).rejects.toThrow(/API routes/)
        expect(fetchFn).not.toHaveBeenCalled()
    })

    it('calls onAuthError on a 401 from history, connections and configuration, keeping ApiError fields', async () => {
        const onAuthError = vi.fn()
        const fetchFn = vi.fn(async () => json({ detail: 'expired' }, 401))
        const client = createClient({ baseUrl: '', fetchFn, onAuthError })

        await expect(client.history.list()).rejects.toMatchObject({ name: 'HistoryApiError', status: 401, detail: 'expired' })
        await expect(client.connections.list()).rejects.toBeInstanceOf(ApiError)
        await expect(client.configuration()).rejects.toMatchObject({ status: 401 })
        expect(onAuthError).toHaveBeenCalledTimes(3)
    })

    it('streams a run to the agui endpoint, merging per-run headers case-insensitively', async () => {
        const fetchFn = vi.fn(async () => sse([
            { type: 'RUN_STARTED', threadId: 't1', runId: 'r1' },
            { type: 'RUN_FINISHED', threadId: 't1', runId: 'r1' },
        ]))
        const client = createClient({ baseUrl: 'http://api/p', headers: { Authorization: 'Bearer old', 'X-App': 'a' }, fetchFn })
        const events: AguiEvent[] = []
        await new Promise<void>((resolve, reject) => {
            client.run(input(), { onEvent: e => events.push(e), onError: reject, onClose: resolve }, {
                headers: { authorization: 'Bearer new' },
            })
        })

        expect(events.map(e => e.type)).toEqual(['RUN_STARTED', 'RUN_FINISHED'])
        const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit]
        expect(url).toBe('http://api/p/agui')
        const sent = new Headers(init.headers)
        expect(sent.get('authorization')).toBe('Bearer new')
        expect(sent.get('x-app')).toBe('a')
        expect(sent.get('accept')).toBe('text/event-stream')
    })

    it('uses shared transport and auth hooks for async iteration', async () => {
        const onAuthError = vi.fn()
        const fetchFn = vi.fn(async () => json({ detail: 'expired' }, 401))
        const client = createClient({ baseUrl: '/prefix', fetchFn, onAuthError, headers: { 'X-App': 'chat' } })
        const run = client.stream('Hello', { threadId: 't1' })
        expect(run.input.messages[0].content).toBe('Hello')
        expect(run.threadId).toBe('t1')
        await expect(run[Symbol.asyncIterator]().next()).rejects.toMatchObject({ status: 401 })
        expect(fetchFn).toHaveBeenCalledWith('/prefix/agui', expect.objectContaining({
            headers: expect.objectContaining({ 'x-app': 'chat' }),
        }))
        expect(onAuthError).toHaveBeenCalledOnce()
    })

    it('reports a refused run through onAuthError and onError', async () => {
        const onAuthError = vi.fn()
        const client = createClient({ baseUrl: '', fetchFn: vi.fn(async () => json({ detail: 'expired' }, 401)), onAuthError })
        const error = await new Promise<Error>((resolve) => {
            client.run(input(), { onEvent: () => {}, onError: resolve, onClose: () => {} })
        })
        expect(error).toBeInstanceOf(RunAgentError)
        expect(error).toMatchObject({ status: 401, detail: 'expired' })
        expect(onAuthError).toHaveBeenCalledTimes(1)
    })
})
