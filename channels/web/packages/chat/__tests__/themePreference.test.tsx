/**
 * The theme a reader picks survives the reload that follows it.
 *
 * The switcher only ever set React state, so the next load fell back to the server's
 * `defaultTheme` — the reader re-picked their theme on every visit. Two halves have to hold for
 * the fix to be real: the pick is stored, and the config response that lands a moment *after*
 * mount does not overwrite it. The second is what makes this worth a test — it is a race, and a
 * naive "restore on mount" passes a shallow test and still loses the theme on a real server.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'

// jsdom implements no scrolling; the follow-the-stream effect calls scrollTo on mount.
Element.prototype.scrollTo = () => {}

const AGUI_URL = 'http://api.test/agui'
const THEME_PREF_KEY = 'agui.theme'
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

/** A server offering three themes, `default` first — so a regression to "the server always wins"
 *  shows up as a concrete wrong theme rather than as the one the test happened to pick. */
function stubFetch(
    config: Record<string, unknown> = {
        ui: {
            themes: {
                available: ['default', 'deepsense', 'ragbits'],
                default: 'default',
            },
        },
    }
) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
            const url = input.toString()
            if (url.endsWith('/api/config')) return json(config)
            if (url.includes('/api/conversations')) return json({ conversations: [] })
            throw new Error(`unexpected fetch: ${url}`)
        })
    )
}

const renderWidget = (props: Record<string, unknown> = {}) =>
    render(<ChatWidget url={AGUI_URL} token="embed-token" variant="full" {...props} />)

/** The theme in force, as the widget's root element reports it. `default` is written as no
 *  attribute at all — the token set it names is the unprefixed one. */
const themeOnScreen = (container: HTMLElement) =>
    container.firstElementChild?.getAttribute('data-agui-theme') ?? 'default'

const cycle = async () => {
    const button = await screen.findByRole('button', { name: /Cycle theme/ })
    fireEvent.click(button)
}

beforeEach(() => {
    vi.stubGlobal('localStorage', storage)
    vi.stubGlobal(
        'matchMedia',
        vi.fn(() => ({
            matches: true,
            addEventListener: () => {},
            removeEventListener: () => {},
        }))
    )
    stubFetch()
})

afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
})

describe('the picked theme', () => {
    it('is still in force after a reload', async () => {
        const first = renderWidget()
        await waitFor(() => expect(themeOnScreen(first.container)).toBe('default'))

        await cycle() // default -> deepsense
        expect(themeOnScreen(first.container)).toBe('deepsense')
        expect(localStorage.getItem(THEME_PREF_KEY)).toBe('deepsense')

        // A fresh mount is a reload: the stored pick wins, and the config response that lands
        // after it must not put the server's default back.
        cleanup()
        const second = renderWidget()
        expect(themeOnScreen(second.container)).toBe('deepsense')
        await waitFor(() => expect(fetch).toHaveBeenCalled())
        expect(themeOnScreen(second.container)).toBe('deepsense')
    })

    it('gives way to the server default when the reader has never picked one', async () => {
        const { container } = renderWidget()
        await waitFor(() => expect(themeOnScreen(container)).toBe('default'))
        expect(localStorage.getItem(THEME_PREF_KEY)).toBeNull()
    })

    it('is forgotten when the deployment stops offering it', async () => {
        // A stale preference would otherwise leave the reader on a theme whose stylesheet is gone.
        localStorage.setItem(THEME_PREF_KEY, 'retired-theme')
        const { container } = renderWidget()

        await waitFor(() => expect(themeOnScreen(container)).toBe('default'))
        expect(localStorage.getItem(THEME_PREF_KEY)).toBeNull()
    })

    it('never touches the shared key when the host forces a theme', async () => {
        // An embedded widget takes its look from the page around it; writing here would repaint
        // the standalone app on its next load.
        localStorage.setItem(THEME_PREF_KEY, 'deepsense')
        const { container } = renderWidget({ theme: 'ragbits' })

        await waitFor(() => expect(fetch).toHaveBeenCalled())
        expect(themeOnScreen(container)).toBe('ragbits')
        expect(localStorage.getItem(THEME_PREF_KEY)).toBe('deepsense')
    })
})
