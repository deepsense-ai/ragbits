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

describe('fetchUiConfig reads the published upload limits', () => {
    const limits = { max_bytes: 10, max_count: 2, max_total_bytes: 15, allowed_mime_types: ['image/png'] }
    const configWith = async (ui: Record<string, unknown>) => {
        stubFetch({ ok: true, status: 200, statusText: 'OK', json: async () => ({ ui }) })
        return fetchUiConfig('http://x')
    }

    it('maps ui.upload_limits to composer limits while uploads are on', async () => {
        await expect(configWith({ supports_upload: true, upload_limits: limits })).resolves.toMatchObject({
            supportsUpload: true,
            uploadLimits: { maxSizeBytes: 10, maxAttachments: 2, maxTotalBytes: 15, allowedMimeTypes: ['image/png'] },
        })
    })

    it('reads a null type list as any declared type', async () => {
        const config = await configWith({ supports_upload: true, upload_limits: { ...limits, allowed_mime_types: null } })
        expect(config.uploadLimits?.allowedMimeTypes).toEqual([])
    })

    it.each([
        ['uploads are off', { supports_upload: false, upload_limits: limits }],
        ['the limits are missing', { supports_upload: true }],
        ['a cap is not a positive integer', { supports_upload: true, upload_limits: { ...limits, max_count: 0 } }],
        ['the type list is empty', { supports_upload: true, upload_limits: { ...limits, allowed_mime_types: [] } }],
    ])('publishes no limits when %s', async (_case, ui) => {
        expect((await configWith(ui)).uploadLimits).toBeNull()
    })
})
