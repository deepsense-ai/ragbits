import { afterEach, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'

afterEach(() => vi.unstubAllGlobals())

it.each([413, 415, 422])('restores the text and files after HTTP %s rejects the input', async status => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'Upload rejected' }), { status })))
    const store = new ChatStore({ url: '/agui' })
    const attachments = [{ name: 'report.pdf', kind: 'document' as const, mimeType: 'application/pdf', data: 'cGRm' }]
    store.sendMessage('Read this', attachments)
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    expect(store.getState().refusedDraft).toEqual({ text: 'Read this', attachments, taken: false })
    expect(store.getState().log.some(entry => entry.type === 'USER_MESSAGE')).toBe(false)
    store.dispose()
})

it('restores an SSE attachment refusal before the run starts', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('data: {"type":"RUN_ERROR","code":"attachments_too_large","message":"Combined files too large"}\n\n', { headers: { 'Content-Type': 'text/event-stream' } })))
    const store = new ChatStore({ url: '/agui' })
    store.sendMessage('Read this')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    expect(store.getState().refusedDraft?.text).toBe('Read this')
    store.dispose()
})
