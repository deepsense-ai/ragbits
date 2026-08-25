import { afterEach, describe, expect, it, vi } from 'vitest'
import { EMPTY_UI_CONFIG, fetchUiConfig } from '../src/config'

afterEach(() => vi.unstubAllGlobals())

function stubFetch(response: Partial<Response> & { json?: () => Promise<unknown> }) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async () => response as unknown as Response)
    )
}

describe('fetchUiConfig treats "config unknown" differently from "config says off"', () => {
    it('a 404 (older server / no ui section) resolves to the empty config', async () => {
        stubFetch({ ok: false, status: 404, statusText: 'Not Found' })
        await expect(fetchUiConfig('http://x')).resolves.toEqual(EMPTY_UI_CONFIG)
    })

    it('a 5xx rejects so authEnabled stays unresolved (never a silent false)', async () => {
        // The exact bug: a transient proxy 500 must not boot the widget with no sign-in gate.
        stubFetch({ ok: false, status: 503, statusText: 'Service Unavailable' })
        await expect(fetchUiConfig('http://x')).rejects.toThrow('503')
    })

    it('an ok body is parsed, reading authentication independently of the ui section', async () => {
        stubFetch({
            ok: true,
            status: 200,
            statusText: 'OK',
            json: async () => ({ authentication: { enabled: true } }),
        })
        const config = await fetchUiConfig('http://x')
        expect(config.authEnabled).toBe(true)
    })
})
