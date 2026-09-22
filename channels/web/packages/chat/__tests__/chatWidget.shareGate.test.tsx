/**
 * The share affordance is gated on the server actually serving share routes.
 *
 * Sharing is an extension (`rb2-shares`, ADR 0059), so a deployment can be built without it —
 * and then every `/api/conversations/{id}/…` share route 404s. Key presence in `/api/config`'s
 * `features` map is how a surface learns an extension is on, so the sidebar's Share button hangs
 * off `'shares' in features` as well as off having a real principal. Without this the widget
 * renders a button whose every call fails, which reads as a broken app rather than a feature the
 * operator chose not to install.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'

// jsdom implements no scrolling; the follow-the-stream effect calls scrollTo on mount.
Element.prototype.scrollTo = () => {}

const AGUI_URL = 'http://api.test/agui'
const SIDEBAR_PREF_KEY = 'agui.sidebar'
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

/** `features` is the only thing that varies — everything else is a server serving one conversation. */
function stubFetch(features: Record<string, unknown>) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
            const url = input.toString()
            if (url.endsWith('/api/config')) return json({ features })
            if (url.includes('/api/conversations')) {
                return json({
                    conversations: [
                        { conversation_id: 'c1', title: 'Tokyo trip', owned: true },
                    ],
                })
            }
            throw new Error(`unexpected fetch: ${url}`)
        })
    )
}

/** jsdom ships no `matchMedia`; the widget reads it to decide whether the rail fits. */
function stubViewport() {
    vi.stubGlobal(
        'matchMedia',
        vi.fn(() => ({
            matches: true,
            addEventListener: () => {},
            removeEventListener: () => {},
        }))
    )
}

// An embed token is a real principal, so the *auth* half of the gate is satisfied throughout:
// what these two cases isolate is the extension half alone.
const renderWidget = () =>
    render(<ChatWidget url={AGUI_URL} token="embed-token" variant="full" />)

/** Share sits in the row's actions menu; open it (when there is one) and look for the item. */
const shareItem = () => {
    const trigger = screen.queryByRole('button', { name: 'Actions for Tokyo trip' })
    if (trigger && trigger.getAttribute('aria-expanded') !== 'true') {
        fireEvent.click(trigger)
    }
    return screen.queryByRole('menuitem', { name: 'Share Tokyo trip' })
}

beforeEach(() => {
    vi.stubGlobal('localStorage', storage)
    localStorage.setItem(SIDEBAR_PREF_KEY, '1')
    stubViewport()
})

afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
})

describe('the share button follows the shares extension', () => {
    it('is offered when the server declares the feature', async () => {
        stubFetch({ shares: {} })
        renderWidget()

        await screen.findByText('Tokyo trip')
        await waitFor(() => expect(shareItem()).toBeInTheDocument())
    })

    it('is absent when the server has no shares extension installed', async () => {
        stubFetch({})
        renderWidget()

        // The row itself renders — this is a server that serves conversations and simply cannot
        // share them, so only the one affordance goes.
        await screen.findByText('Tokyo trip')
        expect(shareItem()).not.toBeInTheDocument()
    })
})
