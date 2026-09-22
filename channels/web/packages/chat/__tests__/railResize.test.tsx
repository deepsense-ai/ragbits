/**
 * The rail's drag handle: the reader sets the sidebar's width, within bounds.
 *
 * What's guarded here is the part a stylesheet can't express — that a drag moves the width by the
 * pointer's delta, that neither a drag nor a stored preference can take it past the min/max, and
 * that the chosen width survives a remount.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import {
    RAIL_DEFAULT_PX,
    RAIL_MAX_PX,
    RAIL_MIN_PX,
    useRailWidth,
} from '../src/useRailWidth'

// jsdom implements no scrolling, no pointer capture; the widget uses both.
Element.prototype.scrollTo = () => {}
Element.prototype.setPointerCapture = () => {}
Element.prototype.releasePointerCapture = () => {}
Element.prototype.hasPointerCapture = () => true

const AGUI_URL = 'http://api.test/agui'
const SIDEBAR_PREF_KEY = 'agui.sidebar'
const RAIL_WIDTH_KEY = 'agui.railWidth'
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

/** jsdom ships no `PointerEvent`; React dispatches on the event *name*, so a MouseEvent carrying
 *  a pointerId reaches the same handlers with a usable `clientX`. */
const pointer = (type: string, clientX: number) => {
    const event = new MouseEvent(type, { bubbles: true, clientX, button: 0 })
    Object.defineProperty(event, 'pointerId', { value: 1 })
    return event
}

const drag = (handle: Element, from: number, to: number) => {
    fireEvent(handle, pointer('pointerdown', from))
    fireEvent(handle, pointer('pointermove', to))
    fireEvent(handle, pointer('pointerup', to))
}

const renderWidget = () =>
    render(<ChatWidget url={AGUI_URL} token="embed-token" variant="full" />)

/** Mounts the widget (rail open, wide viewport) and hands back its resize handle. */
const findHandle = async () => {
    renderWidget()
    await screen.findByText('Tokyo trip')
    return screen.getByRole('separator', { name: 'Resize sidebar' })
}

const railOf = (handle: Element) => handle.closest('.agui-rail') as HTMLElement

beforeEach(() => {
    vi.stubGlobal('localStorage', storage)
    localStorage.setItem(SIDEBAR_PREF_KEY, '1')
    vi.stubGlobal(
        'matchMedia',
        vi.fn(() => ({
            matches: true,
            addEventListener: () => {},
            removeEventListener: () => {},
        }))
    )
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
            const url = input.toString()
            if (url.endsWith('/api/config')) return json({})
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
})

afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
})

describe('rail resize', () => {
    it('widens the rail by the pointer delta and remembers it', async () => {
        const handle = await findHandle()
        drag(handle, 256, 336)

        await waitFor(() =>
            expect(railOf(handle).style.width).toBe(`${RAIL_DEFAULT_PX + 80}px`)
        )
        expect(localStorage.getItem(RAIL_WIDTH_KEY)).toBe(
            String(RAIL_DEFAULT_PX + 80)
        )

        // A fresh mount starts from the remembered width, not the default.
        cleanup()
        const remounted = await findHandle()
        expect(railOf(remounted).style.width).toBe(`${RAIL_DEFAULT_PX + 80}px`)
    })

    it('clamps a drag at both ends', async () => {
        const handle = await findHandle()

        drag(handle, 256, 2000)
        await waitFor(() =>
            expect(railOf(handle).style.width).toBe(`${RAIL_MAX_PX}px`)
        )

        drag(handle, RAIL_MAX_PX, 0)
        await waitFor(() =>
            expect(railOf(handle).style.width).toBe(`${RAIL_MIN_PX}px`)
        )
    })

    it('clamps a stored width that is out of bounds', async () => {
        // A stale preference from an older build (or a hand-edited one) must not be trusted.
        localStorage.setItem(RAIL_WIDTH_KEY, '4000')
        const handle = await findHandle()
        expect(railOf(handle).style.width).toBe(`${RAIL_MAX_PX}px`)
    })

    it('resizes from the keyboard and resets on double-click', async () => {
        const handle = await findHandle()

        fireEvent.keyDown(handle, { key: 'ArrowRight' })
        await waitFor(() =>
            expect(railOf(handle).style.width).toBe(`${RAIL_DEFAULT_PX + 16}px`)
        )
        fireEvent.keyDown(handle, { key: 'End' })
        await waitFor(() =>
            expect(railOf(handle).style.width).toBe(`${RAIL_MAX_PX}px`)
        )
        expect(handle).toHaveAttribute('aria-valuenow', String(RAIL_MAX_PX))

        fireEvent.doubleClick(handle)
        await waitFor(() =>
            expect(railOf(handle).style.width).toBe(`${RAIL_DEFAULT_PX}px`)
        )
    })
})

/**
 * The handle is not always there. It renders behind `showHistory && !compact && wideEnoughForRail`
 * while `useRailWidth` lives in the always-mounted widget, so a drag can outlive the element that
 * started it — and the width can be read on a mount that could never have changed it.
 */
describe('rail resize — when the handle is not there to finish the drag', () => {
    function Harness({ withHandle }: { withHandle: boolean }) {
        const { width, resizing, handleProps } = useRailWidth()
        return (
            <div>
                {withHandle && <div data-testid="handle" {...handleProps} />}
                <span data-testid="state">{`${width}:${resizing}`}</span>
            </div>
        )
    }

    it('releases the document when the handle unmounts mid-drag', () => {
        const { rerender } = render(<Harness withHandle />)
        const handle = screen.getByTestId('handle')

        fireEvent(handle, pointer('pointerdown', 256))
        fireEvent(handle, pointer('pointermove', 300))
        expect(document.body.style.cursor).toBe('col-resize')

        // The rail breakpoint flips, or the host closes the sidebar: the element the pointer is
        // captured to is gone, so no React handler can ever end this drag.
        rerender(<Harness withHandle={false} />)
        act(() => {
            window.dispatchEvent(pointer('pointerup', 320))
        })

        // Without the window backstop `resizing` stays true forever, and with it the whole
        // document keeps the resize cursor and refuses to select text.
        expect(screen.getByTestId('state').textContent).toBe('300:false')
        expect(document.body.style.cursor).toBe('')
        expect(document.body.style.userSelect).toBe('')
    })

    it('does not persist a width it was never asked to change', async () => {
        // Mounting is not a preference. This hook also runs where the handle never renders (an
        // embedded popup, a narrow window), and writing on mount there overwrote a width the
        // reader had dragged in the full app with the one this mount happened to seed.
        localStorage.setItem(RAIL_WIDTH_KEY, String(RAIL_MAX_PX))
        render(<Harness withHandle={false} />)
        await waitFor(() =>
            expect(screen.getByTestId('state').textContent).toBe(
                `${RAIL_MAX_PX}:false`
            )
        )

        localStorage.removeItem(RAIL_WIDTH_KEY)
        cleanup()
        render(<Harness withHandle={false} />)
        await waitFor(() =>
            expect(screen.getByTestId('state').textContent).toBe(
                `${RAIL_DEFAULT_PX}:false`
            )
        )
        expect(localStorage.getItem(RAIL_WIDTH_KEY)).toBeNull()
    })
})
