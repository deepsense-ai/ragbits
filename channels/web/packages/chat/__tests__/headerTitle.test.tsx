/**
 * The chat header names the deployment, not the framework.
 *
 * One origin serves five agents behind the launcher, and every one of them called itself
 * "ragbits / ag-ui console" — the reader could not tell which project's chat they had open. The
 * server now publishes the name it is served under (`/api/config`'s `ui.title`), and the header
 * uses it whenever the host has not passed a title of its own.
 */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'

// jsdom implements no scrolling; the follow-the-stream effect calls scrollTo on mount.
Element.prototype.scrollTo = () => {}

const AGUI_URL = 'http://api.test/agui'
const stored = new Map<string, string>()
const storage = {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => stored.set(key, value),
    removeItem: (key: string) => stored.delete(key),
    clear: () => stored.clear(),
}

const json = (body: unknown) =>
    new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'content-type': 'application/json' },
    })

function stubFetch(ui: Record<string, unknown>) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
            const url = input.toString()
            if (url.endsWith('/api/config')) return json({ ui })
            if (url.includes('/api/conversations')) return json({ conversations: [] })
            throw new Error(`unexpected fetch: ${url}`)
        })
    )
}

const renderWidget = (props: Record<string, unknown> = {}) =>
    render(<ChatWidget url={AGUI_URL} token="embed-token" variant="full" {...props} />)

/** The header's name line, whose text is title + subtitle run together. */
const nameLine = () => screen.getByText(/ragbits|travel|Trip concierge/i).textContent

beforeEach(() => {
    vi.stubGlobal('localStorage', storage)
    // Narrower than the rail: with a rail up the brand moves into it (ADR 0230), and the header
    // names the conversation instead.
    vi.stubGlobal(
        'matchMedia',
        vi.fn((query: string) => ({
            matches: !query.includes('1024px'),
            addEventListener: () => {},
            removeEventListener: () => {},
        }))
    )
})

afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
})

describe('the chat header', () => {
    it('calls the deployment by the name the server publishes', async () => {
        stubFetch({ title: 'travel' })
        renderWidget()

        await waitFor(() => expect(screen.getByText('travel')).toBeInTheDocument())
        // The console subtitle goes with the fallback name; a project that has its own is not
        // the protocol console.
        expect(nameLine()).toBe('travel')
        expect(screen.queryByText(/ag-ui console/)).toBeNull()
    })

    it('falls back to the framework name when the server publishes none', async () => {
        stubFetch({})
        renderWidget()

        await waitFor(() => expect(fetch).toHaveBeenCalled())
        expect(nameLine()).toBe('ragbits/ ag-ui console')
    })

    it('lets the host override the server name', async () => {
        stubFetch({ title: 'travel' })
        renderWidget({ title: 'Trip concierge' })

        await waitFor(() => expect(fetch).toHaveBeenCalled())
        expect(screen.getByText('Trip concierge')).toBeInTheDocument()
        expect(screen.queryByText('travel')).toBeNull()
    })
})
