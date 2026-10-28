import { afterEach, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'

afterEach(() => vi.unstubAllGlobals())

it('forwards fresh metadata on sends and resumes without changing the resume payload', async () => {
    const fetcher = vi.fn(async (_url: unknown, options?: RequestInit) => {
        const input = JSON.parse(options!.body as string)
        return new Response(`data: ${JSON.stringify({ type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId })}\n\ndata: ${JSON.stringify({ type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId })}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } })
    })
    vi.stubGlobal('fetch', fetcher)
    let timezone = 'Europe/Warsaw'
    const getForwardedProps = vi.fn(() => ({ timezone }))
    const store = new ChatStore({ url: '/agui', getForwardedProps })
    store.sendMessage('Hello')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    timezone = 'America/New_York'
    store.respondToConfirmation('confirmation-1', true)
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    const inputs = fetcher.mock.calls.map(([, options]) => JSON.parse(options!.body as string))
    expect(inputs.map(input => input.forwardedProps)).toEqual([{ timezone: 'Europe/Warsaw' }, { timezone: 'America/New_York' }])
    expect(inputs[1].threadId).toBe(inputs[0].threadId)
    expect(inputs[1].resume).toEqual([{ interruptId: 'confirmation-1', status: 'resolved', payload: { approved: true } }])
    expect(inputs[1].messages).toEqual(inputs[0].messages)
    expect(getForwardedProps.mock.calls).toEqual([[{ resume: false }], [{ resume: true }]])
    store.dispose()
})

it('does not mutate the log when the host metadata callback fails', () => {
    const store = new ChatStore({ url: '/agui', getForwardedProps: () => { throw new Error('host failed') } })
    expect(() => store.sendMessage('Hello')).toThrow('host failed')
    expect(() => store.respondToConfirmation('confirmation-1', false)).toThrow('host failed')
    expect(store.getState().log).toEqual([])
    expect(store.getState().connection).toBe('idle')
    store.dispose()
})
