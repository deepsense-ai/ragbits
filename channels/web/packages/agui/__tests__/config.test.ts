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

describe('fetchUiConfig resolves the published logo against the API root', () => {
    const logoFrom = async (baseUrl: string, logo_url: unknown) => {
        stubFetch({ ok: true, status: 200, statusText: 'OK', json: async () => ({ ui: { logo_url } }) })
        return (await fetchUiConfig(baseUrl)).logoUrl
    }

    it('a relative logo loads from the agent, not from the page embedding the widget', async () => {
        await expect(logoFrom('https://agents.example.com/helpdesk', 'brand/logo.svg')).resolves.toBe(
            'https://agents.example.com/helpdesk/brand/logo.svg'
        )
    })

    it('keeps absolute and data: URLs as published', async () => {
        await expect(logoFrom('http://x', 'https://cdn.example.com/mark.png')).resolves.toBe(
            'https://cdn.example.com/mark.png'
        )
        await expect(logoFrom('http://x', 'data:image/svg+xml,%3Csvg%2F%3E')).resolves.toBe(
            'data:image/svg+xml,%3Csvg%2F%3E'
        )
    })

    it.each([[null], [''], [42]])('publishes no logo for %j', async (value) => {
        await expect(logoFrom('http://x', value)).resolves.toBeNull()
    })
})

describe('fetchUiConfig reads the added themes (ADR 0272)', () => {
    it('resolves each stylesheet against the API root and drops what it could not wear', async () => {
        stubFetch({
            ok: true,
            status: 200,
            statusText: 'OK',
            json: async () => ({
                ui: {
                    themes: {
                        available: ['ocean', 'ocean-dark'],
                        default: 'ocean',
                        custom: {
                            ocean: { label: 'Ocean', extends: 'deepsense', dark: true, stylesheet: 'api/themes/ocean.css' },
                            plain: { extends: 'default', stylesheet: 'api/themes/plain.css' },
                            'Not An Id': { stylesheet: 'x.css' },
                            nosheet: { label: 'No sheet' },
                        },
                    },
                },
            }),
        })
        const config = await fetchUiConfig('http://x/agent')
        expect(config.customThemes).toEqual({
            ocean: { label: 'Ocean', extends: 'deepsense', dark: true, stylesheet: 'http://x/agent/api/themes/ocean.css' },
            plain: { label: 'plain', extends: null, dark: false, stylesheet: 'http://x/agent/api/themes/plain.css' },
        })
    })
})
