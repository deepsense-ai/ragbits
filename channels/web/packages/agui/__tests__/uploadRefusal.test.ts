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

// Every code the server's request gate refuses an upload with (rb2.core.artifacts.reject_attachments).
it.each(['too_many_attachments', 'attachment_too_large', 'attachments_too_large', 'attachment_type_not_allowed', 'attachment_invalid'])(
    'restores the draft when the gate refuses it with %s before the run starts',
    async code => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response(`data: {"type":"RUN_ERROR","code":"${code}","message":"Refused"}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } })))
        const store = new ChatStore({ url: '/agui' })
        store.sendMessage('Read this')
        await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
        expect(store.getState().refusedDraft?.text).toBe('Read this')
        store.dispose()
    },
)
