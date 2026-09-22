/**
 * ConnectionsPanel — the two things that make the connect flow actually work in a browser:
 *
 *  1. the popup is opened during the click, not after the authorize round-trip (user activation);
 *  2. the callback's `postMessage` is matched against the *API* origin it comes from, not this
 *     window's — in the dev setup those are :8100 and :5173.
 *
 * Both were broken in ways no unit test would have caught by asserting on rendered output alone, so
 * these drive the real handler against a fake popup.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConnectionsPanel } from '@ragbits/agui-react'
import type { ConnectionStatus, ConnectionsClient } from '@ragbits/agui'

afterEach(cleanup)

const API_ORIGIN = 'http://localhost:8100' // deliberately NOT jsdom's window.location.origin
const CONNECTION: ConnectionStatus = {
    id: 'google-calendar',
    displayName: 'Google Calendar',
    description: null,
    connected: false,
    connectable: true,
    authorized: true,
}

function fakePopup() {
    return {
        closed: false,
        close: vi.fn(),
        location: { href: '' },
        document: { write: vi.fn() },
    }
}

/** The panel reads `listing()`; every fake answers it with these rows and this connect-all set. */
function listingOf(connections: ConnectionStatus[], connectAll: string[] = []) {
    return vi.fn().mockResolvedValue({ connections, connectAll })
}

/** A ConnectionsClient stand-in whose authorizeUrl we resolve by hand, to control the await. */
function fakeClient(authorize: Promise<string>, connectAll: string[] = []) {
    const list = listingOf([CONNECTION], connectAll)
    return {
        client: {
            origin: API_ORIGIN,
            listing: list,
            authorizeUrl: vi.fn().mockReturnValue(authorize),
            authorizeAllUrl: vi.fn().mockReturnValue(authorize),
            disconnect: vi.fn(),
        } as unknown as ConnectionsClient,
        list,
    }
}

function deferred<T>() {
    let resolve!: (value: T) => void
    let reject!: (reason?: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

async function clickConnect(client: ConnectionsClient) {
    render(<ConnectionsPanel client={client} />)
    const button = await screen.findByRole('button', { name: 'Connect' })
    fireEvent.click(button)
}

describe('ConnectionsPanel connect flow', () => {
    it('opens the popup during the click, before awaiting the authorize URL', async () => {
        const popup = fakePopup()
        const open = vi.fn().mockReturnValue(popup)
        vi.stubGlobal('open', open)
        const authorize = deferred<string>()
        const { client } = fakeClient(authorize.promise)

        await clickConnect(client)

        // The authorize round-trip has NOT resolved yet — if window.open waited on it, Safari would
        // have consumed the click's user activation and blocked the popup outright.
        expect(open).toHaveBeenCalledOnce()
        expect(open.mock.calls[0][0]).toBe('') // opened blank, navigated once the URL lands
        expect(popup.location.href).toBe('')

        authorize.resolve('https://accounts.google.com/o/oauth2/v2/auth?x=1')
        await waitFor(() =>
            expect(popup.location.href).toBe(
                'https://accounts.google.com/o/oauth2/v2/auth?x=1'
            )
        )
        vi.unstubAllGlobals()
    })

    it('closes the popup and surfaces the error when the authorize call fails', async () => {
        const popup = fakePopup()
        vi.stubGlobal('open', vi.fn().mockReturnValue(popup))
        const authorize = deferred<string>()
        const { client } = fakeClient(authorize.promise)

        await clickConnect(client)
        authorize.reject(new Error('authorize google-calendar failed: HTTP 500'))

        await waitFor(() => expect(popup.close).toHaveBeenCalledOnce())
        expect(
            await screen.findByText('authorize google-calendar failed: HTTP 500')
        ).toBeInTheDocument()
        vi.unstubAllGlobals()
    })

    it('reports a blocked popup instead of hanging on "connecting…"', async () => {
        vi.stubGlobal('open', vi.fn().mockReturnValue(null))
        const { client } = fakeClient(Promise.resolve('https://example.test/auth'))

        await clickConnect(client)

        expect(await screen.findByText(/Popup blocked/)).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Connect' })).toBeEnabled()
        vi.unstubAllGlobals()
    })
})

describe('ConnectionsPanel result message', () => {
    /** The callback page is served by the API, so its message arrives from the API's origin. */
    function postResult(
        popup: ReturnType<typeof fakePopup>,
        origin: string,
        data: unknown
    ) {
        const event = new MessageEvent('message', { data, origin })
        // `source` is a readonly getter on the prototype; an own property shadows it.
        Object.defineProperty(event, 'source', { value: popup })
        window.dispatchEvent(event)
    }

    async function connected() {
        const popup = fakePopup()
        vi.stubGlobal('open', vi.fn().mockReturnValue(popup))
        const { client, list } = fakeClient(Promise.resolve('https://example.test/auth'))
        await clickConnect(client)
        await waitFor(() => expect(list).toHaveBeenCalledOnce()) // the initial load
        return { popup, list }
    }

    it('refetches on a result posted from the API origin', async () => {
        const { popup, list } = await connected()

        postResult(popup, API_ORIGIN, {
            type: 'ragbits:connection-result',
            connectionId: 'google-calendar',
            ok: true,
        })

        await waitFor(() => expect(list).toHaveBeenCalledTimes(2))
        vi.unstubAllGlobals()
    })

    it('ignores a result posted from any other origin', async () => {
        const { popup, list } = await connected()

        // window.location.origin is what the old check compared against — it is NOT where the
        // callback page lives, and an attacker-controlled frame could post from anywhere.
        postResult(popup, window.location.origin, {
            type: 'ragbits:connection-result',
            connectionId: 'google-calendar',
            ok: true,
        })
        postResult(popup, 'https://evil.test', {
            type: 'ragbits:connection-result',
            connectionId: 'google-calendar',
            ok: true,
        })

        await new Promise((r) => setTimeout(r, 20))
        expect(list).toHaveBeenCalledOnce() // still just the initial load
        vi.unstubAllGlobals()
    })
})


describe('ConnectionsPanel non-connectable connections', () => {
    it('renders a label, not a button, when there is no consent flow to run', async () => {
        // A connection authenticated by server-side configuration (a static API key) has no authorize
        // or disconnect route — both 404. Rendering a button would offer an action the API refuses.
        const list = listingOf([
            { ...CONNECTION, id: 'maps', displayName: 'Maps', connected: true, connectable: false },
        ])
        const client = { origin: API_ORIGIN, listing: list, authorizeUrl: vi.fn(), disconnect: vi.fn() } as unknown as ConnectionsClient

        render(<ConnectionsPanel client={client} />)

        expect(await screen.findByText('Available')).toBeInTheDocument()
        // Anchored, not /connect/i: the panel's own section header is a disclosure button named
        // "connections", which that pattern would match. What must not exist is the *action*.
        expect(
            screen.queryByRole('button', { name: /^(Connect|Disconnect)$/ })
        ).not.toBeInTheDocument()
    })
})

describe('ConnectionsPanel unauthorized connections', () => {
    it('states that the connection is unavailable instead of offering a Connect button', async () => {
        // An administrator has not granted this user the connection's role, so `authorize` would
        // 403. A button whose refusal the user cannot interpret is worse than no button: the fix is
        // to ask a person, and the row has to say so.
        const client = {
            origin: API_ORIGIN,
            listing: listingOf([{ ...CONNECTION, authorized: false }]),
            authorizeUrl: vi.fn(),
            disconnect: vi.fn(),
        } as unknown as ConnectionsClient

        render(<ConnectionsPanel client={client} />)

        expect(await screen.findByText('Not available')).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
    })
})

describe('ConnectionsPanel connect all', () => {
    const GMAIL: ConnectionStatus = { ...CONNECTION, id: 'google-gmail', displayName: 'Gmail' }

    it('offers one button for the set the server names, and none when it names nothing', async () => {
        const { client } = fakeClient(Promise.resolve('https://example.test/auth'))
        const { unmount } = render(<ConnectionsPanel client={client} />)
        await screen.findByRole('button', { name: 'Connect' })
        expect(screen.queryByRole('button', { name: /^Connect all/ })).toBeNull()
        unmount()

        const listing = listingOf([CONNECTION, GMAIL], ['google-calendar', 'google-gmail'])
        const withSet = { ...client, listing } as unknown as ConnectionsClient
        render(<ConnectionsPanel client={withSet} />)
        expect(await screen.findByRole('button', { name: 'Connect all (2)' })).toBeInTheDocument()
    })

    it('runs the merged flow through the popup and refetches on its result', async () => {
        const popup = fakePopup()
        vi.stubGlobal('open', vi.fn().mockReturnValue(popup))
        const listing = listingOf([CONNECTION, GMAIL], ['google-calendar', 'google-gmail'])
        const authorizeAllUrl = vi.fn().mockResolvedValue('https://example.test/auth-all')
        const client = {
            origin: API_ORIGIN,
            listing,
            authorizeUrl: vi.fn(),
            authorizeAllUrl,
            disconnect: vi.fn(),
        } as unknown as ConnectionsClient

        render(<ConnectionsPanel client={client} />)
        fireEvent.click(await screen.findByRole('button', { name: 'Connect all (2)' }))

        await waitFor(() => expect(popup.location.href).toBe('https://example.test/auth-all'))
        expect(authorizeAllUrl).toHaveBeenCalledOnce()
        expect(client.authorizeUrl).not.toHaveBeenCalled()

        // The callback page keys a merged result on "*", not on any one connection.
        const event = new MessageEvent('message', {
            data: { type: 'ragbits:connection-result', connectionId: '*', ok: true },
            origin: API_ORIGIN,
        })
        Object.defineProperty(event, 'source', { value: popup })
        window.dispatchEvent(event)

        await waitFor(() => expect(listing).toHaveBeenCalledTimes(2))
        vi.unstubAllGlobals()
    })
})
