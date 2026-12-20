import { afterEach, describe, expect, it, vi } from 'vitest'
import { apiRequestUrl, createApiTransport, requireApiSuccess } from '../src/transport'

afterEach(() => vi.unstubAllGlobals())

describe('API transport', () => {
    it('preserves prefixes and cookies, merges Headers case-insensitively, and leaves bodies untouched', async () => {
        const response = new Response(null, { status: 204 })
        const fetchMock = vi.fn().mockResolvedValue(response)
        vi.stubGlobal('fetch', fetchMock)
        const form = new FormData()
        form.set('file', 'contents')
        const request = createApiTransport({ apiUrl: 'https://api.test/project/', headers: { Authorization: 'Bearer old' } })
        expect(await request('/api/files', { method: 'POST', body: form, headers: new Headers({ authorization: 'Bearer new' }) })).toBe(response)
        expect(fetchMock).toHaveBeenCalledWith('https://api.test/project/api/files', {
            credentials: 'include', method: 'POST', body: form, headers: { authorization: 'Bearer new' },
        })
    })

    it.each(['https://evil.test/api', '//evil.test/api', '/\\evil.test/api', '/../outside', '/%2e%2e/outside', '/api\n/escape'])('refuses an escaping route before sending credentials: %s', async (path) => {
        const fetchMock = vi.fn()
        vi.stubGlobal('fetch', fetchMock)
        const request = createApiTransport({ apiUrl: 'https://api.test/project', headers: { Authorization: 'Bearer private' } })
        await expect(request(path)).rejects.toThrow(/API routes/)
        expect(fetchMock).not.toHaveBeenCalled()
    })

    it('supports relative API bases and encoded query values', () => {
        expect(apiRequestUrl('/project/', '/api/search?q=https%3A%2F%2Fexample.test')).toBe('/project/api/search?q=https%3A%2F%2Fexample.test')
        expect(apiRequestUrl('', '/api/config')).toBe('/api/config')
    })

    it('notifies expiry once, leaving response presentation to the caller', async () => {
        const onAuthError = vi.fn()
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 401 })))
        const request = createApiTransport({ apiUrl: '', onAuthError })
        await expect(request('/api/memory').then(requireApiSuccess)).rejects.toMatchObject({ status: 401, message: 'Your session expired — sign in and try again.' })
        expect(onAuthError).toHaveBeenCalledTimes(1)
    })

    it('does not send an already aborted request or report expiry after cancellation', async () => {
        const scope = new AbortController()
        const onAuthError = vi.fn()
        const fetchMock = vi.fn(async () => {
            scope.abort()
            return new Response('{}', { status: 401 })
        })
        vi.stubGlobal('fetch', fetchMock)
        const request = createApiTransport({ apiUrl: '', onAuthError })
        await expect(request('/api/memory', { signal: scope.signal })).rejects.toMatchObject({ name: 'AbortError' })
        await expect(request('/api/memory', { signal: scope.signal })).rejects.toMatchObject({ name: 'AbortError' })
        expect(fetchMock).toHaveBeenCalledTimes(1)
        expect(onAuthError).not.toHaveBeenCalled()
    })

    it.each(['not json', 'null', '{"detail": []}'])('falls back safely for an unusable error body: %s', async (body) => {
        await expect(requireApiSuccess(new Response(body, { status: 503 }))).rejects.toMatchObject({ status: 503, message: 'Request failed (503).' })
    })

    it('reads an HTTP-date retry delay and keeps custom wording separate from the detail', async () => {
        const now = Date.UTC(2026, 0, 1)
        const clock = vi.spyOn(Date, 'now').mockReturnValue(now)
        try {
            const response = new Response('{"detail":"slow down"}', {
                status: 429,
                headers: { 'Retry-After': new Date(now + 12000).toUTCString() },
            })
            await expect(requireApiSuccess(response, 'Please wait')).rejects.toMatchObject({
                status: 429, message: 'Please wait', detail: 'slow down', retryAfterSeconds: 12, response,
            })
        } finally {
            clock.mockRestore()
        }
    })

    it('uses server detail and keeps the error response readable', async () => {
        const response = new Response('{"detail":"Memory full"}', { status: 422 })
        await expect(requireApiSuccess(response)).rejects.toMatchObject({ status: 422, message: 'Memory full', response })
        expect(await response.json()).toEqual({ detail: 'Memory full' })
    })

    it('does not decode successful streams, non-JSON bodies or 204 responses', async () => {
        const text = new Response('data: event\n\n', { headers: { 'content-type': 'text/event-stream' } })
        expect(await requireApiSuccess(text)).toBe(text)
        expect(await text.text()).toBe('data: event\n\n')
        const empty = new Response(null, { status: 204 })
        expect(await requireApiSuccess(empty)).toBe(empty)
    })
})
