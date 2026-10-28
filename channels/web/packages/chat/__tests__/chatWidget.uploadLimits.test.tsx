/**
 * The composer's upload limits come from `/api/config` `ui.upload_limits` (ADR 0102), the same
 * object the request gate enforces. A host prop can still override them; without usable limits
 * the widget offers no uploads rather than pre-validating with guessed caps.
 */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'

Element.prototype.scrollTo = () => {}

const json = (body: unknown) =>
    new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })

const LIMITS = { max_bytes: 1024, max_count: 3, max_total_bytes: 2048, allowed_mime_types: ['image/png', 'application/pdf'] }

function stubConfig(ui: Record<string, unknown>) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
            const url = input.toString()
            if (url.endsWith('/api/config')) return json({ ui: { welcome: { title: 'Config loaded' }, ...ui } })
            if (url.includes('/api/conversations')) return json({ conversations: [] })
            throw new Error(`unexpected fetch: ${url}`)
        })
    )
}

const attach = () => screen.queryByRole('button', { name: 'Attach files' })
const fileInput = () => document.querySelector('input[type=file]')

beforeEach(() => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} })))
})

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

describe('upload limits follow the server config', () => {
    it('offers uploads with the published limits', async () => {
        stubConfig({ supports_upload: true, upload_limits: LIMITS })
        render(<ChatWidget url="http://api.test/agui" token="embed-token" variant="full" />)

        await waitFor(() => expect(attach()).toBeInTheDocument())
        expect(fileInput()).toHaveAttribute('accept', 'image/png,application/pdf,.pdf,.png')
    })

    it.each([
        ['uploads are off', { supports_upload: false, upload_limits: LIMITS }],
        ['the limits are malformed', { supports_upload: true, upload_limits: { ...LIMITS, max_bytes: 'big' } }],
    ])('offers no uploads when %s', async (_case, ui) => {
        stubConfig(ui)
        render(<ChatWidget url="http://api.test/agui" token="embed-token" variant="full" />)

        await screen.findByText('Config loaded')
        expect(attach()).not.toBeInTheDocument()
    })

    it('lets a host override or withhold the published limits', async () => {
        stubConfig({ supports_upload: true, upload_limits: LIMITS })
        const { rerender } = render(
            <ChatWidget
                url="http://api.test/agui"
                token="embed-token"
                variant="full"
                uploadLimits={{ maxSizeBytes: 10, maxAttachments: 1, allowedMimeTypes: ['text/plain'] }}
            />
        )
        await waitFor(() => expect(fileInput()).toHaveAttribute('accept', 'text/plain,.txt'))

        rerender(<ChatWidget url="http://api.test/agui" token="embed-token" variant="full" uploadLimits={null} />)
        expect(attach()).not.toBeInTheDocument()
    })
})
