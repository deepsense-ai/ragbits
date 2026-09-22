import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConnectionsClient } from '../src/connections'
import { fetchUiConfig } from '../src/config'

function mockFetchOnce(body: unknown, ok = true) {
    const fetchMock = vi.fn().mockResolvedValue({
        ok,
        status: ok ? 200 : 500,
        json: async () => body,
    })
    vi.stubGlobal('fetch', fetchMock)
    return fetchMock
}

afterEach(() => {
    vi.unstubAllGlobals()
})

describe('fetchUiConfig connections parsing', () => {
    it('reads the connections catalog sibling of ui', async () => {
        mockFetchOnce({
            connections: {
                available: [
                    {
                        id: 'google-calendar',
                        display_name: 'Google Calendar',
                        description: 'calendar events',
                    },
                ],
            },
        })
        const config = await fetchUiConfig('http://api')
        expect(config.connections).toEqual([
            {
                id: 'google-calendar',
                displayName: 'Google Calendar',
                description: 'calendar events',
            },
        ])
    })

    it('defaults connections to [] when absent or malformed', async () => {
        mockFetchOnce({ connections: { available: 'nope' } })
        expect((await fetchUiConfig('http://api')).connections).toEqual([])

        mockFetchOnce({})
        expect((await fetchUiConfig('http://api')).connections).toEqual([])
    })

    it('falls back displayName to id and drops entries with no id', async () => {
        mockFetchOnce({
            connections: {
                available: [{ id: 'slack' }, { display_name: 'no id here' }],
            },
        })
        const config = await fetchUiConfig('http://api')
        expect(config.connections).toEqual([
            { id: 'slack', displayName: 'slack', description: null },
        ])
    })
})

describe('ConnectionsClient', () => {
    it('defaults connectable to true, so a server without the flag keeps working', async () => {
        mockFetchOnce({ connections: [{ id: 'a', connected: true }] })
        const [row] = await new ConnectionsClient({ baseUrl: 'http://x' }).list()
        expect(row.connectable).toBe(true)

        mockFetchOnce({ connections: [{ id: 'a', connected: true, connectable: false }] })
        const [staticRow] = await new ConnectionsClient({ baseUrl: 'http://x' }).list()
        expect(staticRow.connectable).toBe(false)
    })

    it('exposes the API origin the popup callback page posts from', () => {
        // The callback page is served by the API, so its `postMessage` arrives from *this* origin —
        // not the frontend's. The panel checks against it, and the two routinely differ.
        expect(new ConnectionsClient({ baseUrl: 'http://localhost:8100' }).origin).toBe(
            'http://localhost:8100'
        )
        expect(
            new ConnectionsClient({ baseUrl: 'http://api.example.test:8100/' }).origin
        ).toBe('http://api.example.test:8100')
        // A relative baseUrl (same-origin deployment) resolves against the current document.
        expect(new ConnectionsClient({ baseUrl: '' }).origin).toBe(
            window.location.origin
        )
    })

    it('list maps rows and defaults connected to false', async () => {
        mockFetchOnce({
            connections: [
                {
                    id: 'google-calendar',
                    display_name: 'Google Calendar',
                    description: 'cal',
                    connected: true,
                },
                { id: 'slack' },
            ],
        })
        const client = new ConnectionsClient({ baseUrl: 'http://api/' })
        expect(await client.list()).toEqual([
            {
                id: 'google-calendar',
                displayName: 'Google Calendar',
                description: 'cal',
                connected: true,
                connectable: true,
                // Absent from the row: a server predating the flag gates nothing, so the client
                // defaults it open rather than hiding every connection it cannot classify.
                authorized: true,
            },
            {
                id: 'slack',
                displayName: 'slack',
                description: null,
                connected: false,
                connectable: true,
                authorized: true,
            },
        ])
    })

    it('listing reads connect_all and defaults it to [] on a server without it', async () => {
        mockFetchOnce({ connections: [{ id: 'a' }, { id: 'b' }], connect_all: ['a', 'b', 7] })
        const client = new ConnectionsClient({ baseUrl: 'http://api' })
        expect((await client.listing()).connectAll).toEqual(['a', 'b'])

        mockFetchOnce({ connections: [{ id: 'a' }] })
        expect((await client.listing()).connectAll).toEqual([])
    })

    it('authorizeAllUrl asks the merged route and passes return_to', async () => {
        const fetchMock = mockFetchOnce({ authorize_url: 'https://accounts.google/all' })
        const client = new ConnectionsClient({ baseUrl: 'http://api' })
        expect(await client.authorizeAllUrl('http://host/page')).toBe('https://accounts.google/all')
        const called = fetchMock.mock.calls[0][0] as string
        expect(called).toContain('/api/connections/authorize-all?')
        expect(called).toContain(`return_to=${encodeURIComponent('http://host/page')}`)
    })

    it('authorizeUrl returns the server-provided URL and passes return_to', async () => {
        const fetchMock = mockFetchOnce({ authorize_url: 'https://accounts.google/x' })
        const client = new ConnectionsClient({ baseUrl: 'http://api' })
        const url = await client.authorizeUrl('google-calendar', 'http://host/page')
        expect(url).toBe('https://accounts.google/x')
        const called = fetchMock.mock.calls[0][0] as string
        expect(called).toContain('/api/connections/google-calendar/authorize')
        expect(called).toContain(`return_to=${encodeURIComponent('http://host/page')}`)
    })

    it('disconnect issues a DELETE', async () => {
        const fetchMock = mockFetchOnce({ success: true })
        const client = new ConnectionsClient({ baseUrl: 'http://api' })
        await client.disconnect('google-calendar')
        expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: 'DELETE' })
    })

    it('throws on a non-ok response', async () => {
        mockFetchOnce({}, false)
        const client = new ConnectionsClient({ baseUrl: 'http://api' })
        await expect(client.list()).rejects.toThrow(/HTTP 500/)
    })
})
