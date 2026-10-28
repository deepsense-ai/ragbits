/**
 * Opening a share link in ChatWidget — the host-driven (`shareToken`) path for the embedded variant,
 * and the URL-driven path the full/standalone app keeps.
 *
 * These drive the real widget over a stubbed `fetch`, so what's under test is the whole trigger →
 * resolve → open → read-only chain, not a mocked-out middle. Note there is no redemption step
 * (ADR 0017): the token resolves to a conversation id and the *read* is what grants access, so
 * the request is an idempotent GET and opening the same link twice is ordinary, not a double-spend.
 */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'

// jsdom implements no scrolling at all, and the widget's follow-the-stream effect calls
// `scrollTo` on its own container as soon as a transcript renders — unpolyfilled it throws
// out of a passive effect and tears the whole tree down.
Element.prototype.scrollTo = () => {}

const URL_BASE = 'http://api.test'
const AGUI_URL = `${URL_BASE}/agui`

/** One replayed user turn — enough to render a transcript without dragging in block rendering. */
const REPLAY = {
    turns: [{ user: { message_id: 'm1', content: 'a shared question' }, events: [] }],
    feedback: {},
    // A shared conversation is by definition someone else's, and this link grants read — together
    // that is what drives the read-only render.
    owned: false,
    permission: 'read',
}

type ResolveOutcome =
    | { ok: true; conversationId: string }
    | { ok: false; status: number; detail: string }

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
        status,
        headers: { 'content-type': 'application/json' },
    })

/** Routes just the endpoints the widget touches on this path; anything else is a test bug. */
function stubFetch(resolve: ResolveOutcome = { ok: true, conversationId: 'c1' }, replay: object = REPLAY) {
    const calls: string[] = []
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input.toString()
        calls.push(url)
        if (url.endsWith('/api/config')) return json({})
        if (url.includes('/api/share-links/')) {
            return resolve.ok
                ? json({ conversation_id: resolve.conversationId })
                : json({ detail: resolve.detail }, resolve.status)
        }
        if (url.includes('/api/conversations/')) return json(replay)
        throw new Error(`unexpected fetch: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    return {
        calls,
        resolved: () => calls.filter((u) => u.includes('/api/share-links/')),
    }
}

const readOnlyNote = () => screen.queryByText(/Shared with you · read-only/)
const composer = () => screen.queryByLabelText('Message the agent')

beforeEach(() => {
    window.history.replaceState({}, '', '/')
})

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

describe('embedded widget: host-driven share opening', () => {
    it('opens the conversation for the token the host passes, read-only', async () => {
        const net = stubFetch()
        render(
            <ChatWidget
                url={AGUI_URL}
                token="embed-token"
                variant="embedded"
                shareToken="tok-abc"
            />
        )

        await waitFor(() => expect(net.resolved()).toHaveLength(1))
        expect(net.resolved()[0]).toBe(
            `${URL_BASE}/api/share-links/tok-abc`
        )
        // The conversation opened, and opened read-only: no composer, just the notice.
        await screen.findByText('a shared question')
        expect(readOnlyNote()).toBeInTheDocument()
        expect(composer()).not.toBeInTheDocument()
    })

    it('offers no composer on a conversation its owner holds read-only (a report excerpt)', async () => {
        const net = stubFetch(
            { ok: true, conversationId: 'c1' },
            { ...REPLAY, owned: true, permission: 'read' }
        )
        render(
            <ChatWidget
                url={AGUI_URL}
                token="embed-token"
                variant="embedded"
                shareToken="tok-abc"
            />
        )

        await waitFor(() => expect(net.resolved()).toHaveLength(1))
        await screen.findByText('a shared question')
        expect(composer()).not.toBeInTheDocument()
        // The owner's own read-only conversation is not "shared with you".
        expect(readOnlyNote()).not.toBeInTheDocument()
        expect(screen.getByRole('note')).toHaveTextContent('Read-only')
    })

    it('never reads the host page’s ?share= param', async () => {
        // The host's query string belongs to the host — a `?share=` there may not even be ours.
        window.history.replaceState({}, '', '/docs?share=not-ours&page=2')
        const net = stubFetch()
        render(<ChatWidget url={AGUI_URL} token="embed-token" variant="embedded" />)

        await waitFor(() =>
            expect(net.calls.some((u) => u.endsWith('/api/config'))).toBe(true)
        )
        expect(net.resolved()).toHaveLength(0)
        // …and the widget left the host's URL exactly as it found it.
        expect(window.location.search).toBe('?share=not-ours&page=2')
    })

    it('resolves once per token, not once per render', async () => {
        const net = stubFetch()
        const { rerender } = render(
            <ChatWidget url={AGUI_URL} variant="embedded" shareToken="tok-abc" />
        )
        await waitFor(() => expect(net.resolved()).toHaveLength(1))

        rerender(
            <ChatWidget
                url={AGUI_URL}
                variant="embedded"
                shareToken="tok-abc"
                title="renamed"
            />
        )
        await waitFor(() => expect(screen.getByText('renamed')).toBeInTheDocument())
        expect(net.resolved()).toHaveLength(1)

        // A genuinely new link (host routed to another share) is resolved again.
        rerender(
            <ChatWidget url={AGUI_URL} variant="embedded" shareToken="tok-second" />
        )
        await waitFor(() => expect(net.resolved()).toHaveLength(2))
        expect(net.resolved()[1]).toBe(
            `${URL_BASE}/api/share-links/tok-second`
        )
    })
})

describe('embedded widget: share-link failures', () => {
    it('surfaces a 403 (link meant for another account) in the share notice', async () => {
        stubFetch({
            ok: false,
            status: 403,
            detail: 'This invite was sent to a different address.',
        })
        render(
            <ChatWidget url={AGUI_URL} token="embed-token" variant="embedded" shareToken="tok" />
        )

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('This invite was sent to a different address.')
        // Nothing was opened, so nothing is read-only.
        expect(readOnlyNote()).not.toBeInTheDocument()
    })

    it('surfaces a 404 (expired or revoked link) in the share notice', async () => {
        stubFetch({ ok: false, status: 404, detail: 'This share link has expired.' })
        render(
            <ChatWidget url={AGUI_URL} token="embed-token" variant="embedded" shareToken="tok" />
        )

        expect(await screen.findByRole('alert')).toHaveTextContent(
            'This share link has expired.'
        )
    })

    it('treats a 401 as an expired embed token and tells the host', async () => {
        // The embedded widget can't run a login to recover the way the full app can.
        stubFetch({ ok: false, status: 401, detail: 'Not authenticated' })
        const onAuthError = vi.fn()
        render(
            <ChatWidget
                url={AGUI_URL}
                token="stale-token"
                variant="embedded"
                shareToken="tok"
                onAuthError={onAuthError}
            />
        )

        expect(await screen.findByRole('alert')).toHaveTextContent(
            /session has expired/i
        )
        await waitFor(() => expect(onAuthError).toHaveBeenCalledTimes(1))
    })
})

describe('full variant: URL-driven share opening', () => {
    it('still opens ?share= from its own URL and strips the param', async () => {
        window.history.replaceState({}, '', '/?share=tok-url&keep=1')
        const net = stubFetch()
        render(<ChatWidget url={AGUI_URL} />)

        await waitFor(() => expect(net.resolved()).toHaveLength(1))
        expect(net.resolved()[0]).toBe(
            `${URL_BASE}/api/share-links/tok-url`
        )
        await screen.findByText('a shared question')
        expect(readOnlyNote()).toBeInTheDocument()
        // The token is stripped from the URL once used; unrelated params survive.
        await waitFor(() => expect(window.location.search).toBe('?keep=1'))
    })

    it('ignores shareToken — its URL is the one trigger, so it can’t open twice', async () => {
        window.history.replaceState({}, '', '/?share=tok-url')
        const net = stubFetch()
        render(<ChatWidget url={AGUI_URL} shareToken="tok-prop" />)

        await waitFor(() => expect(net.resolved()).toHaveLength(1))
        expect(net.resolved()[0]).toContain('tok-url')
        await screen.findByText('a shared question')
        // Settle: nothing kicks off a second resolve for the prop.
        expect(net.resolved()).toHaveLength(1)
    })
})
